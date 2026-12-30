"""품질: 흐림(라플라시안 분산)·밝기·암부 클립·dHash, 완전중복 해시, 비슷한/연사 묶음 계산 (명세 §5).

숫자 계산은 1024 썸네일(thumbs.py)에서 한다 — 원본을 다시 읽지 않는다. 병렬 작업 함수는 picklable.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Callable, Iterable

import numpy as np
from PIL import Image

from . import applevision, config
from .common import (abs_path, cancelled, ensure_tables, mark_step, pending_items, pool_map)
from .meta import taken_naive
from .thumbs import thumb_path


# ---------------------------------------------------------------- 순수 계산


def load_gray(path: str, edge: int = config.QUALITY_GRAY_EDGE) -> np.ndarray:
    with Image.open(path) as im:
        im.load()
        g = im.convert("L")
    g.thumbnail((edge, edge))
    return np.asarray(g, dtype=np.float32)


def blur_score(g: np.ndarray) -> float:
    """4-이웃 라플라시안의 분산. 낮을수록 흐림."""
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    lap = (-4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:])
    return float(lap.var())


def exposure(g: np.ndarray) -> tuple[float, float]:
    """(평균 밝기 0~255, 암부 클립 비율)."""
    return float(g.mean()), float((g <= config.DARK_PIXEL_MAX).mean())


def dhash(g: np.ndarray) -> str:
    """64bit dHash(9x8 가로 차분) -> 16자리 16진수."""
    im = Image.fromarray(np.clip(g, 0, 255).astype(np.uint8)).resize((9, 8), Image.BOX)
    a = np.asarray(im, dtype=np.int16)
    bits = (a[:, 1:] > a[:, :-1]).flatten()
    v = 0
    for b in bits:
        v = (v << 1) | int(b)
    return f"{v:016x}"


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def metrics(g: np.ndarray) -> dict:
    mean, clip = exposure(g)
    return {"blur": blur_score(g), "bright": mean, "dark_clip": clip, "dhash": dhash(g)}


def quality_job(job: tuple) -> tuple:
    """(item_id, thumb_path) -> (item_id, dict|None, error|None). 프로세스 풀용."""
    item_id, tp = job
    try:
        return item_id, metrics(load_gray(tp)), None
    except FileNotFoundError:
        return item_id, None, "missing-thumb"
    except Exception as e:                                  # noqa: BLE001
        return item_id, None, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- 단계 실행


def run_quality(db, root, item_ids: Iterable[int] | None = None,
                progress: Callable[[int, int], None] | None = None, cancel=None,
                workers: int = config.DECODE_WORKERS, use_vision: bool = True) -> dict:
    """사진(kind=photo)만. 썸네일 단계가 끝난 항목이 대상. 숫자 계산은 풀, Apple Vision 은 이 스레드에서 순차."""
    ensure_tables(db)
    rows = [r for r in pending_items(db, config.STEP_QUALITY, item_ids, kinds=("photo",))
            if thumb_path(root, r["id"]).is_file()]
    summary = {"done": 0, "vision": 0, "errors": [], "vision_available": applevision.available()}
    total = len(rows)
    jobs = [(r["id"], str(thumb_path(root, r["id"]))) for r in rows]
    vision_todo = use_vision and applevision.available()
    n = 0
    with db.batch() as b:
        c = db.conn()
        for item_id, m, err in pool_map(quality_job, jobs, workers, cancel):
            n += 1
            if m is None:
                summary["errors"].append((item_id, err))
            else:
                c.execute(
                    "INSERT INTO quality(item_id, blur, bright, dark_clip, dhash, sha256) VALUES(?,?,?,?,?,NULL) "
                    "ON CONFLICT(item_id) DO UPDATE SET blur=excluded.blur, bright=excluded.bright, "
                    "dark_clip=excluded.dark_clip, dhash=excluded.dhash, sha256=NULL",
                    (item_id, m["blur"], m["bright"], m["dark_clip"], m["dhash"]))
                c.execute("UPDATE item_meta SET sha_size=NULL, sha_mtime=NULL WHERE item_id=?", (item_id,))
                mark_step(c, item_id, config.STEP_QUALITY)
                summary["done"] += 1
                if vision_todo:
                    v = applevision.analyze(str(thumb_path(root, item_id)))
                    if v is not None:
                        c.execute("UPDATE quality SET face_q=?, is_utility=?, labels=? WHERE item_id=?",
                                  (v["face_q"], None if v["is_utility"] is None else int(v["is_utility"]),
                                   json.dumps({"cls": v["labels"], "aes": v["aesthetics"]}, ensure_ascii=False),
                                   item_id))
                        mark_step(c, item_id, config.STEP_VISION)
                        summary["vision"] += 1
            b.tick()
            if progress:
                progress(n, total)
    return summary


def run_vision_only(db, root, item_ids: Iterable[int] | None = None, cancel=None) -> int:
    """quality 는 끝났지만 vision 이 안 된 사진(예: 나중에 Vision 이 가능해짐)만 Vision 실행."""
    if not applevision.available():
        return 0
    rows = [r for r in pending_items(db, config.STEP_VISION, item_ids, kinds=("photo",))
            if thumb_path(root, r["id"]).is_file()
            and db.conn().execute("SELECT 1 FROM quality WHERE item_id=?", (r["id"],)).fetchone()]
    n = 0
    with db.batch() as b:
        c = db.conn()
        for r in rows:
            if cancelled(cancel):
                break
            v = applevision.analyze(str(thumb_path(root, r["id"])))
            if v is None:
                continue
            c.execute("UPDATE quality SET face_q=?, is_utility=?, labels=? WHERE item_id=?",
                      (v["face_q"], None if v["is_utility"] is None else int(v["is_utility"]),
                       json.dumps({"cls": v["labels"], "aes": v["aesthetics"]}, ensure_ascii=False), r["id"]))
            mark_step(c, r["id"], config.STEP_VISION)
            n += 1
            b.tick()
    return n


# ---------------------------------------------------------------- 완전중복 (크기 -> qhash -> sha256)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_dup_groups(db, root, items: list, progress=None, cancel=None) -> tuple[list[list[int]], int]:
    """items(행들, 범위 안) 중 완전히 같은 파일 묶음. (size, qhash) 가 같은 것끼리만 sha256 을 계산해
    같은 해시끼리 묶는다(sha256 은 같은 크기 후보에만). 반환 ([[id,...],...], 새로 계산한 sha 수)."""
    buckets: dict[tuple, list] = {}
    for r in items:
        if r["qhash"]:
            buckets.setdefault((r["size"], r["qhash"]), []).append(r)
    cands = [v for v in buckets.values() if len(v) > 1]
    c = db.conn()
    todo = sum(len(v) for v in cands)
    done = 0
    groups: list[list[int]] = []
    computed = 0
    with db.batch() as b:
        for bucket in cands:
            by_sha: dict[str, list[int]] = {}
            for r in bucket:
                if cancelled(cancel):
                    return groups, computed
                row = c.execute("SELECT q.sha256, m.sha_size, m.sha_mtime FROM items i "
                                "LEFT JOIN quality q ON q.item_id=i.id LEFT JOIN item_meta m ON m.item_id=i.id "
                                "WHERE i.id=?", (r["id"],)).fetchone()
                sha = row["sha256"] if row else None
                if not (sha and row["sha_size"] == r["size"] and row["sha_mtime"] == r["mtime"]):
                    try:
                        sha = sha256_file(abs_path(root, r["rel"]))
                    except FileNotFoundError:
                        c.execute("UPDATE items SET gone=1 WHERE id=?", (r["id"],))
                        continue
                    c.execute("INSERT INTO quality(item_id, sha256) VALUES(?,?) "
                              "ON CONFLICT(item_id) DO UPDATE SET sha256=excluded.sha256", (r["id"], sha))
                    c.execute("INSERT INTO item_meta(item_id, sha_size, sha_mtime) VALUES(?,?,?) "
                              "ON CONFLICT(item_id) DO UPDATE SET sha_size=excluded.sha_size, "
                              "sha_mtime=excluded.sha_mtime", (r["id"], r["size"], r["mtime"]))
                    computed += 1
                    b.tick()
                by_sha.setdefault(sha, []).append(r["id"])
                done += 1
                if progress:
                    progress(done, todo)
            groups.extend(sorted(v) for v in by_sha.values() if len(v) > 1)
    return groups, computed


# ---------------------------------------------------------------- 비슷한 / 연사 묶음 (순수 함수)


def best_score(face_q, blur, bright) -> float:
    sharp = min(max((blur or 0.0) / config.BEST_SHARP_REF, 0.0), 1.0)
    br = 1.0 - min(abs((bright if bright is not None else config.BEST_BRIGHT_MID) - config.BEST_BRIGHT_MID)
                   / config.BEST_BRIGHT_MID, 1.0)
    return config.BEST_W_FACE * (face_q or 0.0) + config.BEST_W_SHARP * sharp + config.BEST_W_BRIGHT * br


def _pick_best(members: list[dict]) -> int:
    """정보 보유(xmp 인물·GPS·키워드 / 라이브: has_info) 사진 우선, 그다음 품질 점수, 동점은 작은 id."""
    return max(members, key=lambda m: (bool(m.get("has_info")),
                                       best_score(m.get("face_q"), m.get("blur"), m.get("bright")),
                                       -m["id"]))["id"]


def burst_groups(items: list[dict]) -> list[dict]:
    """같은 폴더 + 같은 BurstUUID(2장 이상). items: id, folder, burst_id, face_q, blur, bright. 최대 장수 제한 없음."""
    by: dict[tuple, list[dict]] = {}
    for it in items:
        if it.get("burst_id"):
            by.setdefault((it["folder"], it["burst_id"]), []).append(it)
    out = []
    for mem in by.values():
        if len(mem) > 1:
            mem = sorted(mem, key=lambda m: m["id"])
            out.append({"kind": "burst", "members": [m["id"] for m in mem], "best": _pick_best(mem)})
    return out


def similar_groups(items: list[dict], exclude: set[int] | None = None) -> list[dict]:
    """같은 폴더 안에서, 묶음 기준 사진(첫 장) 대비 dHash ≤ 10 + 촬영 60초 이내(연쇄 금지·최대 12장).
    시각이 (기준 또는 후보 쪽에) 없으면 mtime 은 쓰지 않고 dHash ≤ 6 만.
    items: id, folder, taken(datetime|None), dhash(str|None), face_q, blur, bright, rel. exclude = 이미 다른 묶음에 든 id."""
    exclude = exclude or set()
    by_folder: dict[str, list[dict]] = {}
    for it in items:
        if it.get("dhash") and it["id"] not in exclude:
            by_folder.setdefault(it["folder"], []).append(it)
    out = []
    far = datetime.max
    for folder, mem in by_folder.items():
        mem.sort(key=lambda m: (m["taken"] is None, m["taken"] or far, m["rel"]))
        used: set[int] = set()
        for i, a in enumerate(mem):
            if a["id"] in used:
                continue
            grp = [a]
            for bb in mem[i + 1:]:
                if len(grp) >= config.GROUP_MAX:
                    break
                if bb["id"] in used:
                    continue
                if a["taken"] is not None and bb["taken"] is not None:
                    if (bb["taken"] - a["taken"]).total_seconds() > config.SIMILAR_SECONDS:
                        break                               # 시각순 정렬이라 이후도 모두 초과
                    limit = config.SIMILAR_DHASH_MAX
                else:
                    limit = config.SIMILAR_DHASH_NO_TIME
                if hamming(a["dhash"], bb["dhash"]) <= limit:
                    grp.append(bb)
            if len(grp) > 1:
                for m in grp:
                    used.add(m["id"])
                out.append({"kind": "similar", "members": [m["id"] for m in grp], "best": _pick_best(grp)})
    return out
