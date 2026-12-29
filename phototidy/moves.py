"""이동 · 되돌리기 · reconcile (P1 · P2 · P5 · §4 moves).

데이터 안전이 최우선이다. 규칙:
- 버림(drop) 결정 항목만, 바구니 확인 토큰(confirm_token)이 맞을 때만 옮긴다.
- 이동 직전 재검증: ★5·xmp 파싱 재확인, 결정 시 (size, mtime) 대조(다르면 결정 → 미결정·제외),
  완전중복/연사 묶음의 남는 구성원 0 이면 거부(이미 옮긴 구성원도 버림으로 셈), 남는 구성원 os.stat 확인,
  볼륨(st_dev) 같음.
- 순서: ① DB intent 커밋 + `_삭제예정/.batches/<batch>.json` 매니페스트(fsync)
        ② 묶음(사진 + 동반 파일) 단위로 목적지 충돌 검사(대소문자 무시·NFC, 디렉터리 목록 비교)
           → 충돌이면 묶음 전체에 같은 접미사 → `renamex_np(RENAME_EXCL)` 로 이동, 실패면 그 묶음을 되돌림
        ③ done 표시 + F_FULLFSYNC.
- 되돌리기도 같은 규칙(원위치에 파일 있으면 접미사), 되돌린 항목 결정은 미결정으로.
  DB 없이 매니페스트만으로도 동작(`undo_from_manifest`).
- 파일은 지우지 않는다(이동만). 덮어쓰기는 RENAME_EXCL 로 구조적으로 불가.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import hashlib
import json
import os
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import config
from .db import TidyDB, fullfsync, fullfsync_dir
from .scan import Scope, ckey, split_ext
from .xmp import read_xmp

MANIFEST_VERSION = 1
_KNOWN_EXTS = (config.PHOTO_EXTS | config.VIDEO_EXTS | config.RAW_EXTS | config.SIDECAR_EXTS)


class MoveRejected(RuntimeError):
    """이동 묶음 전체 거부(토큰 불일치·볼륨 다름·renamex_np 없음 등)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 결과 자료형


@dataclass
class MoveResult:
    batch: str | None
    moved: int = 0                                    # 옮긴 항목(사진) 수
    moved_files: int = 0                              # 옮긴 파일 수(동반 포함)
    skipped: list[dict] = field(default_factory=list)  # {item_id, rel, reason, detail}
    reset_undecided: list[int] = field(default_factory=list)   # 파일이 바뀌어 미결정으로 돌린 항목
    warnings: list[str] = field(default_factory=list)
    manifest: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UndoResult:
    batch: str | None
    restored: int = 0                                 # 되돌린 항목 수
    restored_files: int = 0
    items: list[dict] = field(default_factory=list)   # {item_id, files:[{dst, restored_to}], suffixed}
    missing: list[dict] = field(default_factory=list)  # 휴지 쪽에 없는 파일(캡틴이 비움 등)
    failed: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- 저수준: 경로·이동


def trash_root(root) -> Path:
    return Path(root) / config.TRASH_DIRNAME


def batches_dir(root) -> Path:
    return trash_root(root) / config.MOVE_BATCHES_DIRNAME


def manifest_path(root, batch: str) -> Path:
    return batches_dir(root) / f"{batch}.json"


def _abs(root, rel: str) -> str:
    return os.path.join(str(root), rel)


def _dev_of(path: str) -> int:
    """볼륨 id. 테스트가 monkeypatch 한다."""
    return os.stat(path).st_dev


_renamex = None


def _get_renamex():
    global _renamex
    if _renamex is None:
        lib = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
        try:
            fn = lib.renamex_np
        except AttributeError as e:
            raise OSError(errno.ENOTSUP, "renamex_np 를 쓸 수 없음(macOS 전용)") from e
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        _renamex = fn
    return _renamex


def _rename_excl(src: str, dst: str) -> None:
    """dst 가 있으면 실패(EEXIST)하는 원자적 이름 바꾸기. 볼륨이 다르면 EXDEV."""
    fn = _get_renamex()
    r = fn(os.fsencode(src), os.fsencode(dst), config.MOVE_RENAME_EXCL)
    if r != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e), src, None, dst)


def _names_ci(dir_abs: str) -> set[str]:
    """폴더 안 이름들의 비교 키(NFC + casefold). 폴더가 없으면 빈 집합."""
    try:
        return {ckey(n) for n in os.listdir(dir_abs)}
    except FileNotFoundError:
        return set()
    except NotADirectoryError:
        return set()


def _find_ci(dir_abs: str, name: str) -> str | None:
    """폴더 안에서 대소문자 무시·NFC 로 같은 이름의 실제 이름."""
    k = ckey(name)
    try:
        for n in os.listdir(dir_abs):
            if ckey(n) == k:
                return n
    except OSError:
        return None
    return None


def suffixed_name(name: str, n: int | None) -> str:
    """`IMG_1.HEIC.xmp` + 2 -> `IMG_1 (tidy-2).HEIC.xmp`. 알려진 확장자(최대 2겹) 앞에 붙여 짝 관계를 유지."""
    if not n:
        return name
    base, exts = name, ""
    for _ in range(2):
        stem, ext = os.path.splitext(base)
        if stem and ext.lower() in _KNOWN_EXTS:
            exts = ext + exts
            base = stem
        else:
            break
    return f"{base}{config.MOVE_SUFFIX_FMT.format(n=n)}{exts}"


def _with_suffix(rel: str, n: int | None) -> str:
    d, name = os.path.split(rel)
    s = suffixed_name(name, n)
    return f"{d}/{s}" if d else s


def _pick_suffix(targets: list[str], taken: dict[str, set[str]], base_dir: str) -> int | None:
    """targets(base_dir 기준 상대경로들)가 모두 비어 있게 되는 접미 번호(None = 접미 없음).

    taken: 폴더(상대) -> 이미 있는 이름 키(디렉터리 목록 + 이번 묶음에서 예약한 것).
    """
    def free(n):
        seen = set()
        for t in targets:
            d, name = os.path.split(_with_suffix(t, n))
            if d not in taken:
                taken[d] = _names_ci(os.path.join(base_dir, d) if d else base_dir)
            k = ckey(name)
            if k in taken[d] or (d, k) in seen:
                return False
            seen.add((d, k))
        return True

    if free(None):
        return None
    for n in range(config.MOVE_SUFFIX_FIRST, config.MOVE_SUFFIX_MAX + 1):
        if free(n):
            return n
    raise OSError(errno.EEXIST, "빈 접미사 번호를 찾지 못함")


def _reserve(targets: list[str], n: int | None, taken: dict[str, set[str]]) -> list[str]:
    out = []
    for t in targets:
        s = _with_suffix(t, n)
        d, name = os.path.split(s)
        taken.setdefault(d, set()).add(ckey(name))
        out.append(s)
    return out


def _write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        fullfsync(f.fileno())
    os.replace(tmp, path)
    fullfsync_dir(path.parent)


def _read_json(path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _move_bundle(base_src: str, base_dst: str, pairs: list[tuple[str, str]]) -> tuple[bool, str | None, bool]:
    """pairs = [(src_rel, dst_rel)] 를 차례로 이동. 실패하면 이미 옮긴 것을 되돌린다.

    반환 (성공, 오류 문구, 되돌리기까지 성공했나).
    """
    done: list[tuple[str, str]] = []
    try:
        for s, d in pairs:
            dst_abs = os.path.join(base_dst, d)
            os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
            _rename_excl(os.path.join(base_src, s), dst_abs)
            done.append((s, d))
        return True, None, True
    except OSError as e:
        msg = f"{type(e).__name__}: {e}"
        rollback_ok = True
        for s, d in reversed(done):
            try:
                _rename_excl(os.path.join(base_dst, d), os.path.join(base_src, s))
            except OSError:
                rollback_ok = False
        return False, msg, rollback_ok


# ---------------------------------------------------------------- 바구니 · 항목 정보


def _scope_obj(scope) -> Scope | None:
    if scope is None:
        return None
    if isinstance(scope, Scope):
        return scope
    return Scope(list(scope))


def _scope_list(scope) -> list[str] | None:
    if scope is None:
        return None
    if isinstance(scope, Scope):
        return None if scope.include is None else ["/".join(p) for p in scope.include]
    return [str(s) for s in scope]


def _moved_ids(c) -> set[int]:
    """지금 휴지 쪽에 있는(또는 이동 중인) 항목 = moves 에 intent/done 행이 있음."""
    return {r[0] for r in c.execute("SELECT DISTINCT item_id FROM moves WHERE state IN ('intent','done')")}


def _drop_rows(db: TidyDB, scope) -> list:
    sc = _scope_obj(scope)
    c = db.conn()
    rows = c.execute(
        "SELECT i.*, d.size AS d_size, d.mtime AS d_mtime, d.at AS d_at FROM items i "
        "JOIN decisions d ON d.item_id = i.id WHERE d.state='drop' ORDER BY i.id").fetchall()
    moved = _moved_ids(c)
    out = []
    for r in rows:
        if r["id"] in moved:
            continue
        if sc is not None and not sc.covers_file(r["rel"]):
            continue
        out.append(r)
    return out


def _db_protected(r) -> str | None:
    if r["rating"] is not None and r["rating"] >= config.MOVE_PROTECT_RATING:
        return "protected_rating5"
    if r["xmp_ok"] == 0:
        return "protected_xmp"
    return None


def _companions(db: TidyDB, item_id: int) -> list:
    return db.conn().execute(
        "SELECT rel, rel_nfc, role, size FROM companions WHERE item_id=? ORDER BY rel_nfc", (item_id,)).fetchall()


def _bundle_files(db: TidyDB, root, r, live: bool, warnings: list[str] | None = None) -> list[dict]:
    """대표 + 동반 파일 목록 [{rel, role, size}].

    DB 의 동반 파일 + (스캔 뒤 xmp 쓰기로 새로 생긴) `<파일명>.xmp` 를 더한다(다른 항목 소유가 아닐 때).
    live=True 면 실제로 있는 파일만(없는 동반 파일은 경고).
    """
    files = [{"rel": r["rel"], "role": "rep", "size": r["size"]}]
    seen = {ckey(r["rel"])}
    for cp in _companions(db, r["id"]):
        k = ckey(cp["rel"])
        if k in seen:
            continue
        if live and not os.path.lexists(_abs(root, cp["rel"])):
            if warnings is not None:
                warnings.append(f"동반 파일이 없어 빼고 옮김: {cp['rel']}")
            continue
        seen.add(k)
        files.append({"rel": cp["rel"], "role": cp["role"], "size": cp["size"]})
    folder = os.path.dirname(r["rel"])
    want = os.path.basename(r["rel"]) + config.XMP_EXT
    actual = _find_ci(_abs(root, folder) if folder else str(root), want)
    if actual:
        rel = f"{folder}/{actual}" if folder else actual
        if ckey(rel) not in seen:
            folder_like = (ckey(folder) + "/%") if folder else "%"
            owned = any(ckey(o["rel_nfc"]) == ckey(rel) for o in db.conn().execute(
                "SELECT rel_nfc FROM companions WHERE item_id<>? AND lower(rel_nfc) LIKE ?",
                (r["id"], folder_like)))
            if not owned:
                try:
                    sz = os.stat(_abs(root, rel)).st_size
                except OSError:
                    sz = None
                seen.add(ckey(rel))
                files.append({"rel": rel, "role": "xmp", "size": sz})
    return files


@dataclass
class _XmpFacts:
    rating5: bool = False
    parse_fail: bool = False
    has_info: bool = False       # 인물·GPS·키워드 중 하나라도
    has_persons: bool = False    # PersonInImage 또는 이름 있는 영역


def _xmp_facts(root, files: list[dict]) -> _XmpFacts:
    f = _XmpFacts()
    for x in files:
        if x["role"] != "xmp" and not x["rel"].lower().endswith(config.XMP_EXT):
            continue
        info = read_xmp(_abs(root, x["rel"]))
        if info is None:
            continue
        if not info.ok:
            f.parse_fail = True
            continue
        if info.rating is not None and info.rating >= config.MOVE_PROTECT_RATING:
            f.rating5 = True
        persons = bool(info.persons) or any(rg.name for rg in info.regions)
        if persons:
            f.has_persons = True
        if persons or info.gps is not None or info.keywords:
            f.has_info = True
    return f


def _named_face_ids(db: TidyDB) -> set[int]:
    return {r[0] for r in db.conn().execute(
        "SELECT DISTINCT item_id FROM faces WHERE person_id IS NOT NULL "
        "AND (state='confirmed' OR source='xmp') AND state<>'rejected'")}


def _guard_groups(db: TidyDB, item_ids) -> dict[int, list[int]]:
    """item_ids 를 하나라도 포함하는 완전중복/연사 묶음 -> 구성원 전체."""
    ids = set(item_ids)
    if not ids:
        return {}
    kinds = config.MOVE_GUARD_GROUP_KINDS
    q = ("SELECT g.id AS gid, gm.item_id AS iid FROM groups g JOIN group_members gm ON gm.group_id=g.id "
         f"WHERE g.kind IN ({','.join('?' * len(kinds))})")
    members: dict[int, list[int]] = {}
    for r in db.conn().execute(q, kinds):
        members.setdefault(r["gid"], []).append(r["iid"])
    return {g: m for g, m in members.items() if ids & set(m)}


def _token_of(root, rows) -> str:
    """바구니 내용 해시 — DB 사실만(항목·결정 시각·결정 시 stat·스캔 stat). 파일 재검증은 이동 때 따로."""
    h = hashlib.sha256()
    h.update(os.path.realpath(str(root)).encode())
    for r in sorted(rows, key=lambda x: x["id"]):
        h.update(json.dumps([r["id"], r["rel_nfc"], r["size"], r["mtime"], r["d_at"], r["d_size"], r["d_mtime"]],
                            ensure_ascii=False).encode())
    return h.hexdigest()[:32]


def _store_token(db: TidyDB, token: str, scope, ids: list[int]) -> None:
    now = time.time()
    with db.transaction() as c:
        c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (f"basket_token:{token}", json.dumps({"scope": _scope_list(scope), "ids": ids, "at": now})))
        rows = c.execute("SELECT key, value FROM meta WHERE key LIKE 'basket_token:%'").fetchall()
        if len(rows) > config.BASKET_TOKEN_KEEP:
            def at(v):
                try:
                    return json.loads(v).get("at", 0)
                except ValueError:
                    return 0
            old = sorted(rows, key=lambda x: at(x["value"]))[:len(rows) - config.BASKET_TOKEN_KEEP]
            for o in old:
                c.execute("DELETE FROM meta WHERE key=?", (o["key"],))


def basket_summary(db: TidyDB, root, scope=None) -> dict:
    """버림 결정 항목들의 바구니 요약 + confirm_token (§9.2 확인창 · §10 /api/basket).

    반환: {count, bytes, companions, named_faces, protected_skipped, gone_skipped, edited_count,
           info_only_here_count, confirm_token, ids}
    - 보호(★5·xmp 파싱 실패)는 count 에서 빠지고 protected_skipped 로만 센다(P2).
    - 토큰은 meta 에 보관(서버 재시작에도 유효). 이동 때 같은 범위로 다시 계산해 맞아야 옮긴다.
    """
    rows = _drop_rows(db, scope)
    named_db = _named_face_ids(db)
    movable, tokened = [], []
    protected = gone = 0
    out = {"count": 0, "bytes": 0, "companions": 0, "named_faces": 0, "protected_skipped": 0,
           "gone_skipped": 0, "edited_count": 0, "info_only_here_count": 0}
    facts: dict[int, _XmpFacts] = {}
    for r in rows:
        if r["gone"]:
            gone += 1
            continue
        if _db_protected(r):
            protected += 1
            continue
        tokened.append(r)
        files = _bundle_files(db, root, r, live=False)
        fx = _xmp_facts(root, files)
        if fx.rating5 or fx.parse_fail:
            protected += 1
            continue
        facts[r["id"]] = fx
        movable.append(r)
        out["count"] += 1
        out["bytes"] += sum(int(f["size"] or 0) for f in files)
        out["companions"] += len(files) - 1
        if any(f["role"] == "edit" for f in files):
            out["edited_count"] += 1
        if fx.has_persons or r["id"] in named_db:
            out["named_faces"] += 1

    # "이 사본에만 인물/위치 정보": 완전중복 묶음에서 이 항목엔 정보가 있고 남는 구성원엔 없음
    movable_ids = {r["id"] for r in movable}
    moved = _moved_ids(db.conn())
    c = db.conn()
    dup_members: dict[int, list[int]] = {}
    for g in c.execute("SELECT g.id AS gid, gm.item_id AS iid FROM groups g JOIN group_members gm "
                       "ON gm.group_id=g.id WHERE g.kind='dup'"):
        dup_members.setdefault(g["gid"], []).append(g["iid"])
    keeper_info: dict[int, bool] = {}

    def info_of(iid: int) -> bool:
        if iid not in keeper_info:
            row = c.execute("SELECT i.*, NULL AS d_size, NULL AS d_mtime, NULL AS d_at FROM items i WHERE id=?",
                            (iid,)).fetchone()
            if row is None:
                keeper_info[iid] = False
            else:
                files = _bundle_files(db, root, row, live=False)
                keeper_info[iid] = _xmp_facts(root, files).has_info or any(f["role"] == "live" for f in files)
        return keeper_info[iid]

    for iid in movable_ids:
        if not facts[iid].has_info:
            continue
        for mem in dup_members.values():
            if iid not in mem:
                continue
            keepers = [m for m in mem if m not in movable_ids and m not in moved]
            if keepers and not any(info_of(k) for k in keepers):
                out["info_only_here_count"] += 1
                break

    out["protected_skipped"] = protected
    out["gone_skipped"] = gone
    token = _token_of(root, tokened)
    _store_token(db, token, scope, [r["id"] for r in tokened])
    out["confirm_token"] = token
    out["ids"] = [r["id"] for r in movable]
    return out


# ---------------------------------------------------------------- 이동


def _new_batch_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def _skip(res: MoveResult, r, reason: str, detail: str = "") -> None:
    res.skipped.append({"item_id": r["id"], "rel": r["rel"], "reason": reason, "detail": detail})


def move_batch(db: TidyDB, root, confirm_token: str) -> MoveResult:
    """바구니를 `_삭제예정/<rel>` 로 옮긴다. 묶음 전체 거부는 MoveRejected, 항목별 제외는 result.skipped."""
    root = str(root)
    c = db.conn()
    rec = db.get_meta(f"basket_token:{confirm_token}") if confirm_token else None
    if rec is None:
        raise MoveRejected("token", "확인 토큰이 맞지 않습니다 — 바구니를 다시 여세요")
    scope = json.loads(rec).get("scope")
    rows_all = _drop_rows(db, scope)
    tokened = [r for r in rows_all if not r["gone"] and not _db_protected(r)]
    if _token_of(root, tokened) != confirm_token:
        raise MoveRejected("token_changed", "확인 뒤 바구니 내용이 바뀌었습니다 — 다시 확인하세요")

    res = MoveResult(batch=None)
    root_dev = _dev_of(root)
    troot = trash_root(root)
    troot.mkdir(exist_ok=True)
    if _dev_of(str(troot)) != root_dev:
        raise MoveRejected("volume", f"{config.TRASH_DIRNAME} 가 다른 볼륨에 있습니다")
    try:
        _get_renamex()
    except OSError as e:
        raise MoveRejected("rename", f"안전 이동(renamex_np)을 쓸 수 없음: {e}") from e

    # --- 항목별 재검증
    bundles: dict[int, list[dict]] = {}
    rows_by_id = {}
    for r in tokened:
        rows_by_id[r["id"]] = r
        w: list[str] = []
        try:
            st = os.stat(_abs(root, r["rel"]))
        except OSError as e:
            _skip(res, r, "missing", e.strerror or "")
            continue
        want_size = r["d_size"] if r["d_size"] is not None else r["size"]
        want_mtime = r["d_mtime"] if r["d_mtime"] is not None else r["mtime"]
        if st.st_size != want_size or st.st_mtime_ns != want_mtime:
            db.set_decision(r["id"], "undecided")
            res.reset_undecided.append(r["id"])
            _skip(res, r, "changed", "결정한 뒤 파일이 바뀌어 미결정으로 되돌림")
            continue
        files = _bundle_files(db, root, r, live=True, warnings=w)
        fx = _xmp_facts(root, files)
        if fx.rating5:
            _skip(res, r, "protected_rating5", "★5")
            continue
        if fx.parse_fail:
            _skip(res, r, "protected_xmp", "xmp 파싱 실패")
            continue
        bad_dev = None
        for f in files:
            try:
                if _dev_of(_abs(root, f["rel"])) != root_dev:
                    bad_dev = f["rel"]
                    break
            except OSError:
                bad_dev = f["rel"]
                break
        if bad_dev:
            _skip(res, r, "other_volume", bad_dev)
            continue
        res.warnings.extend(w)
        bundles[r["id"]] = files

    # --- 완전중복/연사 묶음 가드 (반복: 거부가 새 keeper 를 만들 수 있음)
    moved_done = {x[0] for x in c.execute("SELECT DISTINCT item_id FROM moves WHERE state IN ('intent','done')")}
    while True:
        changed = False
        for gid, members in _guard_groups(db, bundles.keys()).items():
            moving_here = [m for m in members if m in bundles]
            if not moving_here:
                continue
            dropped = set(moving_here) | (set(members) & moved_done)
            keepers = [m for m in members if m not in dropped]
            reason, detail = None, ""
            if not keepers:
                reason, detail = "group_all_dropped", f"묶음 {gid} 의 남는 사진이 없음"
            else:
                for k in keepers:
                    kr = c.execute("SELECT rel, size, gone FROM items WHERE id=?", (k,)).fetchone()
                    ok = False
                    if kr is not None and not kr["gone"]:
                        try:
                            ok = os.stat(_abs(root, kr["rel"])).st_size == kr["size"]
                        except OSError:
                            ok = False
                    if not ok:
                        reason = "keeper_missing"
                        detail = f"묶음 {gid} 의 남는 사진 확인 실패: {kr['rel'] if kr else k}"
                        break
            if reason:
                for m in moving_here:
                    _skip(res, rows_by_id[m], reason, detail)
                    del bundles[m]
                changed = True
                break
        if not changed:
            break

    if not bundles:
        return res

    # --- 목적지 계획 (충돌 → 묶음 전체에 같은 접미사)
    batch = _new_batch_id()
    res.batch = batch
    taken: dict[str, set[str]] = {}
    plan: list[tuple[int, list[dict]]] = []
    for iid in sorted(bundles):
        files = bundles[iid]
        srcs = [f["rel"] for f in files]
        try:
            n = _pick_suffix(srcs, taken, str(troot))
        except OSError as e:
            _skip(res, rows_by_id[iid], "move_failed", str(e))
            continue
        dsts = _reserve(srcs, n, taken)
        plan.append((iid, [dict(f, dst=d, suffix=n) for f, d in zip(files, dsts)]))
    if not plan:
        res.batch = None
        return res

    # --- ① intent 커밋 + 매니페스트
    now = int(time.time())
    with db.transaction() as tx:
        for iid, files in plan:
            for f in files:
                cur = tx.execute("INSERT INTO moves(batch,item_id,src,dst,state,at) VALUES(?,?,?,?,?,?)",
                                 (batch, iid, f["rel"], f"{config.TRASH_DIRNAME}/{f['dst']}", "intent", now))
                f["row"] = cur.lastrowid
    db.fullfsync()
    man = {
        "version": MANIFEST_VERSION, "batch": batch, "root": root, "created": now, "state": "intent",
        "trash": config.TRASH_DIRNAME,
        "bundles": [{"item_id": iid, "status": "intent", "suffix": files[0]["suffix"],
                     "files": [{"src": f["rel"], "dst": f"{config.TRASH_DIRNAME}/{f['dst']}", "role": f["role"],
                                "size": f["size"]} for f in files]} for iid, files in plan],
        "undo": [],
    }
    mpath = manifest_path(root, batch)
    try:
        _write_json_atomic(mpath, man)
    except OSError as e:
        with db.transaction() as tx:
            tx.execute("DELETE FROM moves WHERE batch=? AND state='intent'", (batch,))
        raise MoveRejected("manifest", f"매니페스트를 쓰지 못함: {e}") from e
    res.manifest = str(mpath)

    # --- ② 묶음별 이동
    for (iid, files), mb in zip(plan, man["bundles"]):
        pairs = [(f["rel"], f["dst"]) for f in files]
        ok, err, rolled = _move_bundle(root, str(troot), pairs)
        if ok:
            with db.transaction() as tx:
                tx.executemany("UPDATE moves SET state='done', at=? WHERE id=?",
                               [(int(time.time()), f["row"]) for f in files])
            mb["status"] = "done"
            res.moved += 1
            res.moved_files += len(files)
        else:
            if rolled:
                with db.transaction() as tx:
                    tx.executemany("DELETE FROM moves WHERE id=?", [(f["row"],) for f in files])
                mb["status"] = "cancelled"
            else:
                mb["status"] = "failed"               # intent 로 남김 → reconcile 이 정리
                res.warnings.append(f"되돌리기까지 실패 — 다음 시작 때 점검: {rows_by_id[iid]['rel']}")
            _skip(res, rows_by_id[iid], "move_failed", err or "")

    # --- ③ 완료 표시 + fullfsync
    db.fullfsync()
    fullfsync_dir(str(troot))
    man["state"] = "done"
    try:
        _write_json_atomic(mpath, man)
    except OSError as e:
        res.warnings.append(f"매니페스트 완료 표시 실패: {e}")
    if res.moved == 0:
        res.warnings.append("옮긴 사진이 없습니다")
    return res


# ---------------------------------------------------------------- 되돌리기


def _restore_bundles(root: str, bundles: list[dict], res: UndoResult) -> list[dict]:
    """bundles = [{item_id, files:[{src, dst, size, row?}]}] (dst 는 루트 기준 `_삭제예정/...`).

    원위치에 같은 이름(대소문자 무시·NFC)이 있으면 묶음 전체에 같은 접미사. 반환 = 되돌린 묶음 기록들.
    """
    done_records = []
    taken: dict[str, set[str]] = {}
    for b in bundles:
        present, missing = [], []
        for f in b["files"]:
            p = _abs(root, f["dst"])
            ok = os.path.lexists(p)
            if ok and f.get("size") is not None:
                try:
                    ok = os.stat(p).st_size == f["size"]
                except OSError:
                    ok = False
                if not ok:
                    res.warnings.append(f"크기가 달라 되돌리지 않음(다른 파일일 수 있음): {f['dst']}")
            (present if ok else missing).append(f)
        for f in missing:
            res.missing.append({"item_id": b["item_id"], "dst": f["dst"], "src": f["src"]})
        if not present:
            continue
        srcs = [f["src"] for f in present]
        try:
            n = _pick_suffix(srcs, taken, root)
        except OSError as e:
            res.failed.append({"item_id": b["item_id"], "error": str(e)})
            continue
        targets = _reserve(srcs, n, taken)
        pairs = [(f["dst"], t) for f, t in zip(present, targets)]
        ok, err, rolled = _move_bundle(root, root, pairs)
        if not ok:
            res.failed.append({"item_id": b["item_id"], "error": err, "rolled_back": rolled})
            continue
        rec = {"item_id": b["item_id"], "suffixed": n is not None,
               "files": [{"dst": f["dst"], "src": f["src"], "restored_to": t} for f, t in zip(present, targets)],
               "rows": [f.get("row") for f in present]}
        done_records.append(rec)
        res.restored += 1
        res.restored_files += len(present)
        res.items.append({k: rec[k] for k in ("item_id", "suffixed", "files")})
    fullfsync_dir(root)
    return done_records


def _append_undo(mpath: Path, records: list[dict], how: str) -> None:
    if not mpath.exists():
        return
    man = _read_json(mpath)
    man.setdefault("undo", []).append({
        "at": int(time.time()), "how": how,
        "files": [f for r in records for f in r["files"]],
    })
    restored = {f["dst"] for u in man["undo"] for f in u["files"]}
    all_dst = {f["dst"] for b in man["bundles"] if b.get("status") == "done" for f in b["files"]}
    man["state"] = "undone" if all_dst and all_dst <= restored else "partially_undone"
    _write_json_atomic(mpath, man)


def undo_batch(db: TidyDB, root, batch: str) -> UndoResult:
    """이동 묶음 되돌리기. 되돌린 항목 결정 → 미결정, moves.state → undone."""
    root = str(root)
    res = UndoResult(batch=batch)
    _get_renamex()
    rows = db.conn().execute("SELECT * FROM moves WHERE batch=? AND state='done' ORDER BY id", (batch,)).fetchall()
    if not rows:
        res.warnings.append("되돌릴 이동이 없습니다")
        return res
    root_dev = _dev_of(root)
    by_item: dict[int, list] = {}
    for r in rows:
        by_item.setdefault(r["item_id"], []).append(r)
    mpath = manifest_path(root, batch)
    sizes: dict[str, int | None] = {}
    if mpath.exists():
        try:
            for b in _read_json(mpath).get("bundles", []):
                for f in b["files"]:
                    sizes[f["dst"]] = f.get("size")
        except (OSError, ValueError) as e:
            res.warnings.append(f"매니페스트를 읽지 못함: {e}")
    bundles = []
    for iid, rs in by_item.items():
        files = [{"src": r["src"], "dst": r["dst"], "row": r["id"], "size": sizes.get(r["dst"])} for r in rs]
        bad = False
        for f in files:
            p = _abs(root, f["dst"])
            if os.path.lexists(p) and _dev_of(p) != root_dev:
                bad = True
        if bad:
            res.failed.append({"item_id": iid, "error": "다른 볼륨"})
            continue
        bundles.append({"item_id": iid, "files": files})
    records = _restore_bundles(root, bundles, res)
    now = int(time.time())
    with db.transaction() as tx:
        for rec in records:
            tx.executemany("UPDATE moves SET state='undone', at=? WHERE id=?", [(now, x) for x in rec["rows"]])
            tx.execute(
                "INSERT INTO decisions(item_id,state,at,size,mtime) VALUES(?, 'undecided', ?, NULL, NULL) "
                "ON CONFLICT(item_id) DO UPDATE SET state='undecided', at=excluded.at, size=NULL, mtime=NULL",
                (rec["item_id"], now))
    db.fullfsync()
    if records:
        try:
            _append_undo(mpath, records, "db")
        except (OSError, ValueError) as e:
            res.warnings.append(f"매니페스트에 되돌리기 기록 실패: {e}")
    return res


def undo_from_manifest(root, manifest_file) -> UndoResult:
    """DB 없이 매니페스트만으로 되돌리기(`undo-batch` CLI). DB 는 다음 reconcile 이 맞춘다."""
    root = str(root)
    mpath = Path(manifest_file)
    man = _read_json(mpath)
    res = UndoResult(batch=man.get("batch"))
    _get_renamex()
    already = {f["dst"] for u in man.get("undo", []) for f in u["files"]}
    bundles = []
    for b in man.get("bundles", []):
        if b.get("status") not in ("done", "intent", "failed"):
            continue                                       # cancelled = 옮기지 않았음
        files = [dict(f) for f in b["files"] if f["dst"] not in already]
        if files:
            bundles.append({"item_id": b["item_id"], "files": files})
    records = _restore_bundles(root, bundles, res)
    if records:
        _append_undo(mpath, records, "manifest")
    return res


# ---------------------------------------------------------------- reconcile


def reconcile(db: TidyDB, root) -> list[dict]:
    """시작 때 호출. moves 의 intent/done 를 파일 시스템과 맞춘다(§4 moves reconcile 표).

    intent(묶음 단위): src 만 → intent 취소(행 삭제) · dst 만 → done · 일부만 옮겨짐(각 파일이 src 만/dst 만)
                       → 옮겨진 것을 원위치로 되돌리고 취소 · 어느 파일이든 둘 다 있음/둘 다 없음 → 경고(무동작).
    done: dst 없음 → "캡틴이 비움"(info, 묶음별 개수). 매니페스트에 DB 밖 되돌리기 기록이 있으면 undone 반영.
    """
    root = str(root)
    out: list[dict] = []
    c = db.conn()
    now = int(time.time())

    # --- 매니페스트로만 되돌린 것 반영
    for b in [r[0] for r in c.execute("SELECT DISTINCT batch FROM moves WHERE state='done'")]:
        mp = manifest_path(root, b)
        if not mp.exists():
            continue
        try:
            man = _read_json(mp)
        except (OSError, ValueError):
            continue
        undone = {f["dst"] for u in man.get("undo", []) if u.get("how") == "manifest" for f in u["files"]}
        if not undone:
            continue
        rows = c.execute("SELECT id, item_id, dst FROM moves WHERE batch=? AND state='done'", (b,)).fetchall()
        hit = [r for r in rows if r["dst"] in undone and not os.path.lexists(_abs(root, r["dst"]))]
        if hit:
            with db.transaction() as tx:
                for r in hit:
                    tx.execute("UPDATE moves SET state='undone', at=? WHERE id=?", (now, r["id"]))
                for iid in {r["item_id"] for r in hit}:
                    tx.execute("INSERT INTO decisions(item_id,state,at) VALUES(?, 'undecided', ?) "
                               "ON CONFLICT(item_id) DO UPDATE SET state='undecided', at=excluded.at, "
                               "size=NULL, mtime=NULL", (iid, now))
            out.append({"kind": "manifest_undo_applied", "level": "info", "batch": b, "count": len(hit),
                        "message": "매니페스트로 되돌린 이동을 DB 에 반영"})

    # --- intent
    intents = c.execute("SELECT * FROM moves WHERE state='intent' ORDER BY id").fetchall()
    bundles: dict[tuple[str, int], list] = {}
    for r in intents:
        bundles.setdefault((r["batch"], r["item_id"]), []).append(r)
    for (batch, iid), rs in bundles.items():
        states = []
        for r in rs:
            s = os.path.lexists(_abs(root, r["src"]))
            d = os.path.lexists(_abs(root, r["dst"]))
            states.append((r, s, d))
        base = {"batch": batch, "item_id": iid, "files": [{"src": r["src"], "dst": r["dst"]} for r in rs]}
        if any(s and d for _, s, d in states):
            out.append(dict(base, kind="intent_both", level="warn",
                            message="원위치와 휴지 쪽에 모두 파일이 있음 — 아무것도 하지 않음"))
            continue
        if any(not s and not d for _, s, d in states):
            out.append(dict(base, kind="intent_neither", level="warn",
                            message="원위치에도 휴지 쪽에도 파일이 없음 — 아무것도 하지 않음"))
            continue
        if all(s for _, s, _ in states):
            with db.transaction() as tx:
                tx.executemany("DELETE FROM moves WHERE id=?", [(r["id"],) for r in rs])
            out.append(dict(base, kind="intent_cancelled", level="info", message="옮기기 전에 멈춤 — 의도 취소"))
        elif all(d for _, _, d in states):
            with db.transaction() as tx:
                tx.executemany("UPDATE moves SET state='done', at=? WHERE id=?", [(now, r["id"]) for r in rs])
            out.append(dict(base, kind="intent_completed", level="info", message="이미 옮겨져 있음 — 완료로 표시"))
        else:
            moved = [r for r, s, d in states if d]
            ok = True
            back = []
            for r in moved:
                try:
                    _rename_excl(_abs(root, r["dst"]), _abs(root, r["src"]))
                    back.append(r)
                except OSError as e:
                    ok = False
                    out.append(dict(base, kind="intent_partial_failed", level="warn",
                                    message=f"일부만 옮겨진 묶음을 되돌리지 못함: {r['dst']} ({e})"))
                    break
            if ok:
                with db.transaction() as tx:
                    tx.executemany("DELETE FROM moves WHERE id=?", [(r["id"],) for r in rs])
                out.append(dict(base, kind="intent_partial_rolled_back", level="info",
                                message="일부만 옮겨진 묶음을 원위치로 되돌리고 의도 취소"))
            else:
                for r in back:                              # 부분 되돌림을 다시 원상태로
                    try:
                        _rename_excl(_abs(root, r["src"]), _abs(root, r["dst"]))
                    except OSError:
                        pass

    # --- done 인데 dst 없음 = 캡틴이 비움
    emptied: dict[str, int] = {}
    for r in c.execute("SELECT batch, dst FROM moves WHERE state='done'"):
        if not os.path.lexists(_abs(root, r["dst"])):
            emptied[r["batch"]] = emptied.get(r["batch"], 0) + 1
    for b, n in sorted(emptied.items()):
        out.append({"kind": "emptied", "level": "info", "batch": b, "count": n,
                    "message": "캡틴이 비움(휴지 쪽에 없음) — 오류 아님"})
    db.fullfsync()
    return out


def list_batches(db: TidyDB) -> list[dict]:
    """기록 탭용: 이동 묶음별 요약."""
    return [dict(r) for r in db.conn().execute(
        "SELECT batch, state, COUNT(DISTINCT item_id) AS items, COUNT(*) AS files, MAX(at) AS at "
        "FROM moves GROUP BY batch, state ORDER BY at DESC")]
