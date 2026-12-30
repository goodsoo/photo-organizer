"""정리 후보: 묶음(groups) · 이유(reasons) 생성, 대표 순위, "확실" 판정, 후보·묶음 조회 (명세 §5, P1, P2, §9.2).

`rebuild_groups_and_reasons` 는 DB 의 현재 상태에서 dup/similar/burst/blurry/dark/screenshot 이유를 전부 다시 만든다
(싸다 — sha256 만 새 후보에 대해 증분 계산). `claude` 이유(T8)는 건드리지 않는다.
이유 행의 detail = JSON(문구용 짧은 키): g(묶음 id) · rep/best(대표·베스트 id) · ham · info_only_here · info · named ...
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import config, quality, xmp
from .common import abs_path, cancelled, ensure_tables
from .db import MOVED_DONE_IDS_SQL
from .meta import run_meta, taken_naive
from .scan import Scope
from .thumbs import run_thumbs

_CLEAN_RE = re.compile(config.CLEAN_FOLDER_RE)
_SHOT_RE = re.compile(config.SCREENSHOT_NAME_RE, re.I)


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def _root_of(db) -> Path:
    return db.path.parent.parent


def _scope(scope) -> Scope:
    return scope if isinstance(scope, Scope) else Scope(scope)


# ---------------------------------------------------------------- 보호·정보


def is_protected(row) -> bool:
    """★5 또는 xmp 파싱 실패 — 후보에서 제외(P2)."""
    return row["rating"] == config.PROTECT_RATING or row["xmp_ok"] == 0


def xmp_info(db, root, item_id: int, cache: dict | None = None) -> dict:
    """동반 xmp 에서 {named(이름 붙은 인물 있음), gps, keywords, any}. 읽기 실패·없음 = 전부 False."""
    if cache is not None and item_id in cache:
        return cache[item_id]
    out = {"named": False, "gps": False, "keywords": False, "any": False}
    for r in db.conn().execute("SELECT rel FROM companions WHERE item_id=? AND role='xmp'", (item_id,)):
        info = xmp.read_xmp(abs_path(root, r["rel"]))
        if info is None or not info.ok:
            continue
        out["named"] |= bool(info.persons) or any(rg.name for rg in info.regions)
        out["gps"] |= info.gps is not None
        out["keywords"] |= bool(info.keywords)
    out["any"] = out["named"] or out["gps"] or out["keywords"]
    if cache is not None:
        cache[item_id] = out
    return out


# ---------------------------------------------------------------- 대표 순위


def folder_is_clean(folder: str) -> bool:
    return any(p == config.PHONE_FOLDER or _CLEAN_RE.match(p) for p in _nfc(folder).split("/") if p)


def folder_is_albums(folder: str) -> bool:
    return config.ALBUMS_FOLDER in _nfc(folder).split("/")


def rep_rank_key(m: dict):
    """작을수록 대표. m: rating, has_info, live, folder, ncomp, mtime, rel_nfc (+ 선택 nrich).

    F10: ★5 > 별점 > 정보 보유(xmp 인물·GPS·키워드) > 동반 파일 수(RAW·편집본·라이브) > 정리된 폴더
    > 전체 동반 수 > `_albums` 아님 > 오래된 mtime > 경로. nrich 가 없으면 live 만으로 센다(옛 호출자 호환)."""
    rating = m["rating"] or 0
    nrich = m.get("nrich")
    if nrich is None:
        nrich = 1 if m.get("live") else 0
    return (0 if rating == config.PROTECT_RATING else (1 if rating > 0 else 2),     # ★5 > 별점 있음 > 나머지
            0 if m["has_info"] else 1,
            -int(nrich),
            0 if folder_is_clean(m["folder"]) else 1,
            -m["ncomp"],
            1 if folder_is_albums(m["folder"]) else 0,
            m["mtime"],
            m["rel_nfc"])


# ---------------------------------------------------------------- "확실" 판정


def sure_from(reason: str, score: float | None, detail: dict, named_face: bool = False,
              rating: int | None = None) -> bool:
    """일괄 허용(확실) 판정 — 완전중복 전부, 스크린샷 라벨 ≥ 0.8 만. 흐림·어두움·비슷한·연사는 아님.
    이름 붙은 얼굴/xmp 정보가 있는 사진, 별점 1~4 가 있는 사진은 어떤 이유든 아님(no_bulk)."""
    if rating and 0 < rating < config.PROTECT_RATING:
        return False
    if reason == "dup":
        base = True
    elif reason == "screenshot":
        base = (score or 0.0) >= config.SCREENSHOT_SURE
    else:
        base = False
    if not base:
        return False
    if named_face or detail.get("info") or detail.get("named") or detail.get("info_only_here"):
        return False
    return True


def has_named_face(db, item_id: int) -> bool:
    return db.conn().execute(
        "SELECT 1 FROM faces WHERE item_id=? AND person_id IS NOT NULL AND state!='rejected' LIMIT 1",
        (item_id,)).fetchone() is not None


def is_sure(db, item_id: int, reason: str, score: float | None, detail: dict) -> bool:
    row = db.conn().execute("SELECT rating FROM items WHERE id=?", (item_id,)).fetchone()
    # F13: 완전중복은 동반이 "이 사본에만"일 때만 detail.info_only_here 로 막힌다(sure_from). 그 외 이유는 동반 딸리면 일괄 아님
    if reason != "dup" and db.conn().execute(
            "SELECT 1 FROM companions WHERE item_id=? AND role IN ('raw','edit','live') LIMIT 1",
            (item_id,)).fetchone():
        return False
    return sure_from(reason, score, detail, rating=row["rating"] if row else None,
                     named_face=(reason in ("dup", "screenshot") and has_named_face(db, item_id)))


# ---------------------------------------------------------------- 이유 계산 (항목 단위)


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def _screen_aspect(w, h) -> bool:
    if not w or not h:
        return False
    r = max(w, h) / min(w, h)
    return any(abs(r - a) <= config.SCREEN_ASPECT_TOL * a for a in config.SCREEN_ASPECTS)


def item_reasons(r: dict) -> dict[str, tuple[float, dict]]:
    """품질 수치가 있는 사진 한 장의 단독 이유들: {reason: (score, detail)}. r 은 items+quality+item_meta 합친 dict."""
    out: dict[str, tuple[float, dict]] = {}
    blur, bright, clip = r.get("blur"), r.get("bright"), r.get("dark_clip")
    if blur is not None and bright is not None:
        if blur < config.BLUR_VAR_MAX and bright >= config.BLUR_MIN_BRIGHT:
            d = {"blur": round(blur, 1)}
            if blur < config.BLUR_SURE_VAR:
                d["zone"] = "sure"          # "확실" 구간 표시용 — 일괄 버튼은 없음
            out["blurry"] = (round(_clamp(1 - blur / config.BLUR_VAR_MAX), 3), d)
        very_dark = bright < config.DARK_VERY_BRIGHT_MAX       # 아주 어두우면 암부 클립 비율과 무관(F4)
        if bright < config.DARK_BRIGHT_MAX and (very_dark or (clip is not None and clip > config.DARK_CLIP_MIN)):
            cl = max(0.0, (clip or 0.0) - config.DARK_CLIP_MIN)
            s = 0.5 * (1 - bright / config.DARK_BRIGHT_MAX) + 0.5 * cl / (1 - config.DARK_CLIP_MIN)
            out["dark"] = (round(_clamp(s), 3), {"bright": round(bright, 1),
                                                 "clip": round(clip, 2) if clip is not None else None})
    # 스크린샷·문서: Vision 라벨 + isUtility, 또는 Make 없음 + 화면 비율 + 파일명
    best, d = 0.0, {}
    lab = None
    try:
        lab = (json.loads(r["labels"]) or {}).get("cls") if r.get("labels") else None
    except (ValueError, TypeError):
        lab = None
    if lab:
        key = max(config.SCREENSHOT_LABELS, key=lambda k: lab.get(k, 0.0))
        s = lab.get(key, 0.0)
        util = bool(r.get("is_utility"))
        if s >= config.SCREENSHOT_MIN_LABEL and (util or s >= config.SCREENSHOT_LABEL_ALONE):
            best, d = s, {"label": key, "util": int(util)}
    name = r["rel"].rsplit("/", 1)[-1]
    if (not r.get("make")) and _screen_aspect(r.get("w"), r.get("h")) and _SHOT_RE.search(name):
        if config.SCREENSHOT_HEURISTIC_SCORE > best:
            best, d = config.SCREENSHOT_HEURISTIC_SCORE, {"via": "name"}
    if best > 0:
        out["screenshot"] = (round(best, 3), d)
    return out


# ---------------------------------------------------------------- 재계산


def _load_rows(db, scope: Scope) -> list[dict]:
    q = ("SELECT i.*, q.blur, q.bright, q.dark_clip, q.dhash, q.face_q, q.is_utility, q.labels, "
         "m.make, (SELECT COUNT(*) FROM companions c WHERE c.item_id=i.id) AS ncomp, "
         "EXISTS(SELECT 1 FROM companions c WHERE c.item_id=i.id AND c.role='live') AS live, "
         "EXISTS(SELECT 1 FROM companions c WHERE c.item_id=i.id AND c.role='raw') AS has_raw, "
         "EXISTS(SELECT 1 FROM companions c WHERE c.item_id=i.id AND c.role='edit') AS has_edit, "
         "(SELECT COUNT(*) FROM companions c WHERE c.item_id=i.id AND c.role IN ('raw','edit','live')) AS nrich, "
         "EXISTS(SELECT 1 FROM steps s WHERE s.item_id=i.id AND s.step='quality') AS q_done "
         "FROM items i LEFT JOIN quality q ON q.item_id=i.id LEFT JOIN item_meta m ON m.item_id=i.id "
         "WHERE i.gone=0 AND i.id NOT IN (" + MOVED_DONE_IDS_SQL + ")")    # 대표가 휴지에 있을 때만 숨김(F15)
    return [dict(r) for r in db.conn().execute(q) if scope.covers_file(r["rel"])]


def rebuild_groups_and_reasons(db, scope=None, root=None,
                               progress: Callable[[int, int], None] | None = None, cancel=None) -> dict:
    """범위 안 항목으로 groups/group_members/reasons(생성분)를 다시 만든다. root 를 안 주면 DB 위치에서 유도."""
    ensure_tables(db)
    root = Path(root) if root is not None else _root_of(db)
    sc = _scope(scope)
    rows = _load_rows(db, sc)
    byid = {r["id"]: r for r in rows}
    xcache: dict[int, dict] = {}
    summary = {"items": len(rows), "dup_groups": 0, "similar_groups": 0, "burst_groups": 0,
               "reasons": {k: 0 for k in config.GENERATED_REASONS}, "sha_computed": 0}

    # 1) 완전중복 — 파일 읽기(sha256)가 있으니 DB 쓰기 전에
    dup_ids, computed = quality.find_dup_groups(db, root, rows, progress, cancel)
    summary["sha_computed"] = computed
    if cancelled(cancel):
        return summary
    dup_ids = [[i for i in g if i in byid and not byid[i]["gone"]] for g in dup_ids]
    dup_ids = [g for g in dup_ids if len(g) > 1]

    groups: list[dict] = []            # {kind, members, best, rep_info}
    reason_rows: dict[tuple[int, str], tuple[float, dict]] = {}
    dup_candidates: set[int] = set()

    def info_of(iid: int) -> dict:
        return xmp_info(db, root, iid, xcache) if byid[iid]["has_xmp"] else {"named": False, "gps": False,
                                                                           "keywords": False, "any": False}

    for ids in dup_ids:
        mem = []
        for i in ids:
            r = byid[i]
            mem.append({"id": i, "rating": r["rating"], "has_info": info_of(i)["any"], "live": bool(r["live"]),
                        "nrich": r["nrich"], "folder": r["folder"], "ncomp": r["ncomp"], "mtime": r["mtime"],
                        "rel_nfc": r["rel_nfc"]})
        mem.sort(key=rep_rank_key)
        rep = mem[0]["id"]
        groups.append({"kind": "dup", "members": sorted(ids), "best": rep})
        rinfo = info_of(rep)
        for m in mem[1:]:
            i = m["id"]
            dup_candidates.add(i)
            if is_protected(byid[i]):
                continue
            ci = info_of(i)
            d = {"rep": rep, "n": len(ids)}
            # F10·F12: 인물·GPS·키워드 + RAW·편집본·라이브 동반 — 이 사본에만 있으면 표시(일괄·제안대로에서 빠진다)
            mine = {"named": ci["named"], "gps": ci["gps"], "keywords": ci["keywords"],
                    "raw": bool(byid[i]["has_raw"]), "edit": bool(byid[i]["has_edit"]), "live": bool(byid[i]["live"])}
            keep = {"named": rinfo["named"], "gps": rinfo["gps"], "keywords": rinfo["keywords"],
                    "raw": bool(byid[rep]["has_raw"]), "edit": bool(byid[rep]["has_edit"]), "live": bool(byid[rep]["live"])}
            only = [k for k in mine if mine[k] and not keep[k]]
            if only:
                d["info_only_here"] = 1
                d["only"] = only
            reason_rows[(i, "dup")] = (1.0, d)

    # 2) 연사·비슷한 묶음 — 사진 중 품질 계산이 끝난 것(연사는 BurstUUID 만 있으면 됨)
    pool = []
    for r in rows:
        if r["kind"] != "photo" or r["id"] in dup_candidates:
            continue
        pool.append({"id": r["id"], "folder": r["folder"], "rel": r["rel"], "burst_id": r["burst_id"],
                     "taken": taken_naive(r["taken_at"]), "dhash": r["dhash"] if r["q_done"] else None,
                     "face_q": r["face_q"], "blur": r["blur"], "bright": r["bright"],
                     "has_info": bool(r["live"]) or (bool(r["has_xmp"]) and info_of(r["id"])["any"])})
    bgs = quality.burst_groups(pool)
    in_burst = {i for g in bgs for i in g["members"]}
    sgs = quality.similar_groups(pool, exclude=in_burst)
    dh = {p["id"]: p["dhash"] for p in pool}
    for g in bgs + sgs:
        prot = [i for i in g["members"] if is_protected(byid[i])]
        if prot:
            g["best"] = prot[0]            # 보호 사진(★5 등)이 있으면 그걸 남기는 쪽으로 제안
        groups.append(g)
        for i in g["members"]:
            if i == g["best"] or is_protected(byid[i]):
                continue
            ham = None
            if dh.get(i) and dh.get(g["best"]):
                ham = quality.hamming(dh[i], dh[g["best"]])
            s = 0.7 if ham is None else _clamp(1 - ham / (2 * config.SIMILAR_DHASH_MAX))
            d = {"best": g["best"], "n": len(g["members"])}
            if ham is not None:
                d["ham"] = ham
            reason_rows[(i, g["kind"])] = (round(s, 3), d)

    # 3) 항목 단독 이유
    for r in rows:
        if r["kind"] != "photo" or not r["q_done"] or is_protected(r):
            continue
        for k, v in item_reasons(r).items():
            reason_rows[(r["id"], k)] = v

    # 4) DB 반영 — 묶음 id 는 같은 (종류, 구성원 집합)이면 유지
    with db.transaction() as c:
        old: dict[tuple, int] = {}
        mem_by_gid: dict[int, list[int]] = {}
        for gr in c.execute("SELECT group_id, item_id FROM group_members"):
            mem_by_gid.setdefault(gr["group_id"], []).append(gr["item_id"])
        for gr in c.execute("SELECT id, kind FROM groups"):
            old[(gr["kind"], frozenset(mem_by_gid.get(gr["id"], [])))] = gr["id"]
        keep: set[int] = set()
        gid_of: dict[tuple[int, str], int] = {}
        for g in groups:
            key = (g["kind"], frozenset(g["members"]))
            gid = old.get(key)
            if gid is None:
                gid = c.execute("INSERT INTO groups(kind, best) VALUES(?,?)", (g["kind"], g["best"])).lastrowid
                c.executemany("INSERT INTO group_members(group_id, item_id) VALUES(?,?)",
                              [(gid, i) for i in g["members"]])
            else:
                c.execute("UPDATE groups SET best=? WHERE id=?", (g["best"], gid))
            keep.add(gid)
            for i in g["members"]:
                gid_of[(i, g["kind"])] = gid
            summary[g["kind"] + "_groups"] += 1
        for gid in [x for x in old.values() if x not in keep]:
            c.execute("DELETE FROM groups WHERE id=?", (gid,))
        c.execute("DELETE FROM reasons WHERE reason IN (%s)" % ",".join("?" * len(config.GENERATED_REASONS)),
                  config.GENERATED_REASONS)
        for (i, k), (s, d) in reason_rows.items():
            d = dict(d)
            if (i, k) in gid_of:
                d["g"] = gid_of[(i, k)]
            if byid[i]["has_xmp"]:
                inf = info_of(i)
                if inf["any"]:
                    d["info"] = 1
                if inf["named"]:
                    d["named"] = 1
            c.execute("INSERT INTO reasons(item_id, reason, score, detail) VALUES(?,?,?,?)",
                      (i, k, s, json.dumps(d, ensure_ascii=False)))
            summary["reasons"][k] += 1
    return summary


# ---------------------------------------------------------------- 단계 묶음 실행 (폴더 단위 호출용)


def analyze_items(db, root, item_ids, progress=None, cancel=None, workers: int = config.DECODE_WORKERS,
                  use_vision: bool = True) -> dict:
    """항목들(보통 폴더 하나)에 meta -> thumbs -> quality 를 차례로. 끝난 단계는 건너뜀. rebuild 는 호출자가."""
    ids = list(item_ids)
    out = {"meta": run_meta(db, root, ids, progress, cancel)}
    if not cancelled(cancel):
        out["thumbs"] = run_thumbs(db, root, ids, progress, cancel, workers)
    if not cancelled(cancel):
        out["quality"] = quality.run_quality(db, root, ids, progress, cancel, workers, use_vision)
    return out


def folder_item_ids(db, folder: str) -> list[int]:
    return [r["id"] for r in db.conn().execute("SELECT id FROM items WHERE folder=? AND gone=0 ORDER BY id", (folder,))]


# ---------------------------------------------------------------- 조회


def _parse(d):
    try:
        return json.loads(d) if d else {}
    except ValueError:
        return {}


def _reason_dict(db, item_id, reason, score, detail) -> dict:
    return {"reason": reason, "score": score, "detail": detail,
            "sure": is_sure(db, item_id, reason, score, detail)}


_SURE_SQL = """(CASE
  WHEN i.rating BETWEEN 1 AND %(prot)d - 1 THEN 0
  WHEN r.reason='dup' OR (r.reason='screenshot' AND COALESCE(r.score,0) >= %(shot)r) THEN
    (CASE WHEN (CASE WHEN json_valid(r.detail) THEN (COALESCE(json_extract(r.detail,'$.info'),0) <> 0
                                         OR COALESCE(json_extract(r.detail,'$.named'),0) <> 0
                                         OR COALESCE(json_extract(r.detail,'$.info_only_here'),0) <> 0)
               ELSE 0 END) THEN 0
          WHEN r.reason IN ('dup','screenshot') AND EXISTS (SELECT 1 FROM faces f WHERE f.item_id=i.id
               AND f.person_id IS NOT NULL AND f.state!='rejected') THEN 0
          WHEN r.reason<>'dup' AND EXISTS (SELECT 1 FROM companions c WHERE c.item_id=i.id AND c.role IN ('raw','edit','live')) THEN 0
          ELSE 1 END)
  ELSE 0 END)""" % {"prot": config.PROTECT_RATING, "shot": config.SCREENSHOT_SURE}

# 범위 안(scope)·삭제 안 됨·이동 안 됨 이유 행 + sure 계산 (한 번의 쿼리용 조각)
_RS_SQL = ("SELECT r.item_id AS item_id, r.reason AS reason, COALESCE(r.score,0.0) AS score, i.rel AS rel, "
           + _SURE_SQL + " AS sure FROM reasons r JOIN items i ON i.id=r.item_id "
           "WHERE i.gone=0 AND i.id NOT IN (" + MOVED_DONE_IDS_SQL + ") AND tidy_in_scope(i.folder)")


def _bind_scope(db, sc: Scope) -> None:
    """SQL 에서 폴더가 범위 안인지 판정하는 함수 tidy_in_scope 를 연결에 등록(폴더별 캐시)."""
    cache: dict[str, int] = {}

    def f(folder):
        v = cache.get(folder)
        if v is None:
            v = cache[folder] = int(sc.covers_file((folder + "/x") if folder else "x"))
        return v
    db.conn().create_function("tidy_in_scope", 1, f)


def _filter_sql(reason, sure) -> tuple[str, list]:
    w, a = [], []
    if reason is not None:
        w.append("reason=?")
        a.append(reason)
    if sure:
        w.append("sure=1")
    return (" WHERE " + " AND ".join(w)) if w else "", a


def list_candidates(db, scope=None, reason: str | None = None, page: int = 1, sure: bool = False,
                    page_size: int = config.CANDIDATE_PAGE) -> dict:
    """후보 목록: 이번 세션 범위(scope)의 행만, 이유별·점수 내림차순·페이지 60. 결정 상태 포함.
    SQL 로 필터·정렬·LIMIT/OFFSET (수만 장에서도 페이지 1회 조회가 빠르게).
    -> {reasons:[{reason,count}], page, pages, total, score_range:[min,max]|None, items:[{id, thumb, rel, size,
        reasons:[{reason,score,detail,sure}], score, decision, protected, group_id}]}"""
    _bind_scope(db, _scope(scope))
    c = db.conn()
    rs = _RS_SQL
    cnt_where = " WHERE sure=1" if sure else ""
    counts = {r["reason"]: r["n"] for r in c.execute(
        f"SELECT reason, COUNT(*) AS n FROM ({rs}){cnt_where} GROUP BY reason")}
    where, args = _filter_sql(reason, sure)
    total = c.execute(f"SELECT COUNT(DISTINCT item_id) FROM ({rs}){where}", args).fetchone()[0]
    pages = max(1, -(-total // page_size))
    page = max(1, min(page, pages))
    top = c.execute(f"SELECT item_id, MAX(score) AS sc, rel FROM ({rs}){where} GROUP BY item_id "
                    "ORDER BY sc DESC, rel LIMIT ? OFFSET ?", args + [page_size, (page - 1) * page_size]).fetchall()
    items = []
    if top:
        ids = [t["item_id"] for t in top]
        ph = ",".join("?" * len(ids))
        info = {r["id"]: r for r in c.execute(
            f"SELECT i.id, i.rel, i.size, i.rating, i.xmp_ok, COALESCE(d.state,'undecided') AS ds "
            f"FROM items i LEFT JOIN decisions d ON d.item_id=i.id WHERE i.id IN ({ph})", ids)}
        per: dict[int, list[dict]] = {i: [] for i in ids}
        for r in c.execute(
                f"SELECT r.item_id AS item_id, r.reason AS reason, r.score AS score, r.detail AS detail, "
                f"{_SURE_SQL} AS sure FROM reasons r JOIN items i ON i.id=r.item_id "
                f"WHERE r.item_id IN ({ph})", ids):
            per[r["item_id"]].append({"reason": r["reason"], "score": r["score"], "detail": _parse(r["detail"]),
                                      "sure": bool(r["sure"])})
        for t in top:
            iid = t["item_id"]
            row = info[iid]
            rl = per[iid]
            pick = {x["reason"]: x for x in rl}
            gid = None
            for k in ([reason] if reason else []) + ["dup", "burst", "similar"]:
                if k in pick and pick[k]["detail"].get("g"):
                    gid = pick[k]["detail"]["g"]
                    break
            items.append({"id": iid, "rel": row["rel"], "size": row["size"], "decision": row["ds"],
                          "protected": is_protected(row), "reasons": rl, "score": t["sc"], "group_id": gid,
                          "thumb": f"/thumb/{iid}?s=1024"})
    sr = [min(e["score"] for e in items), max(e["score"] for e in items)] if items else None
    return {"reasons": [{"reason": k, "count": counts[k]} for k in config.CANDIDATE_REASONS if k in counts],
            "page": page, "pages": pages, "total": total, "score_range": sr, "items": items}


def get_group(db, group_id: int, scope=None) -> dict | None:
    """-> {id, kind, best, members:[{id, rel, size, is_best, decision, protected, reasons:[...]}]} 또는 None."""
    c = db.conn()
    g = c.execute("SELECT id, kind, best FROM groups WHERE id=?", (group_id,)).fetchone()
    if not g:
        return None
    members = []
    for r in c.execute(
            "SELECT i.id, i.rel, i.size, i.rating, i.xmp_ok, COALESCE(d.state,'undecided') AS ds "
            "FROM group_members gm JOIN items i ON i.id=gm.item_id LEFT JOIN decisions d ON d.item_id=i.id "
            "WHERE gm.group_id=? AND i.gone=0 ORDER BY i.rel_nfc", (group_id,)):
        rs = [_reason_dict(db, r["id"], x["reason"], x["score"], _parse(x["detail"]))
              for x in c.execute("SELECT reason, score, detail FROM reasons WHERE item_id=?", (r["id"],))]
        members.append({"id": r["id"], "rel": r["rel"], "size": r["size"], "is_best": r["id"] == g["best"],
                        "decision": r["ds"], "protected": is_protected(r), "reasons": rs,
                        "thumb": f"/thumb/{r['id']}?s=1024"})
    return {"id": g["id"], "kind": g["kind"], "best": g["best"], "members": members}


def count_candidates(db, scope=None) -> dict:
    _bind_scope(db, _scope(scope))
    c = db.conn()
    total, drop = c.execute(
        f"SELECT COUNT(*), COALESCE(SUM(ds='drop'),0) FROM (SELECT DISTINCT x.item_id, "
        f"COALESCE(d.state,'undecided') AS ds FROM ({_RS_SQL}) x LEFT JOIN decisions d ON d.item_id=x.item_id)"
    ).fetchone()
    return {"candidates": total, "decided_drop": drop}
