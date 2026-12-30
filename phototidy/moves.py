"""이동 · 되돌리기 · reconcile (P1 · P2 · P5 · §4 moves).

데이터 안전이 최우선이다. 규칙:
- 버림(drop) 결정 항목만, 바구니 확인 토큰(confirm_token)이 맞을 때만 옮긴다.
- 이동 직전 재검증: ★5·xmp 파싱 재확인, 결정 시 (size, mtime) 대조(다르면 결정 → 미결정·제외),
  완전중복/연사 묶음의 남는 구성원 0 이면 거부(이미 옮긴 구성원도 버림으로 셈), 남는 구성원 os.stat 확인,
  볼륨(st_dev) 같음.
- 순서: ① DB intent 커밋 + `_삭제예정/.batches/<batch>.json` 매니페스트(fsync)
        ② 묶음(사진 + 동반 파일) 단위로 목적지 충돌 검사(대소문자 무시·NFC, 디렉터리 목록 비교)
           → 충돌이면 묶음 전체에 같은 접미사 → `renamex_np(RENAME_EXCL)` 로 이동, 실패면 그 묶음을 되돌림
        ③ 묶음 목적지 폴더 F_FULLFSYNC → done 커밋.
- 휴지 폴더는 실제 이동 직전에만 만든다. move/undo/reconcile 은 모듈 잠금으로 직렬화.
- 되돌리기도 같은 규칙(원위치에 파일 있으면 접미사 + items/companions rel 갱신), 되돌린 항목 결정은 미결정으로.
  옮기기 전에 매니페스트에 undo intent 기록. 대표 파일이 휴지 쪽에 없는 묶음은 건너뜀(결정 유지).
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
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from functools import wraps
from pathlib import Path

from . import config
from .db import MOVED_IDS_SQL, TidyDB, fullfsync, fullfsync_dir
from .scan import Scope, ckey, nfc, split_ext
from .xmp import read_xmp

MANIFEST_VERSION = 1
_KNOWN_EXTS = (config.PHOTO_EXTS | config.VIDEO_EXTS | config.RAW_EXTS | config.SIDECAR_EXTS)

# 이동·되돌리기·reconcile 은 한 번에 하나만(동시 이동이 서로를 keeper 로 보고 묶음 전부를 옮기는 경합 방지).
_OP_LOCK = threading.Lock()


def _serialized(fn):
    @wraps(fn)
    def inner(*a, **kw):
        with _OP_LOCK:
            return fn(*a, **kw)
    return inner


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
    return {r[0] for r in c.execute(MOVED_IDS_SQL)}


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
    `<파일명>.xmp` 는 대표 파일과 RAW 동반 파일(`<RAW파일명>.xmp`) 둘 다 찾는다.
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
    bases = [r["rel"]] + [f["rel"] for f in files[1:]
                          if f["role"] == "raw" or os.path.splitext(f["rel"])[1].lower() in config.RAW_EXTS]
    for base_rel in bases:
        folder = os.path.dirname(base_rel)
        want = os.path.basename(base_rel) + config.XMP_EXT
        actual = _find_ci(_abs(root, folder) if folder else str(root), want)
        if not actual:
            continue
        rel = f"{folder}/{actual}" if folder else actual
        if ckey(rel) in seen:
            continue
        folder_like = (ckey(folder) + "/%") if folder else "%"
        owned = any(ckey(o["rel_nfc"]) == ckey(rel) for o in db.conn().execute(
            "SELECT rel_nfc FROM companions WHERE item_id<>? AND lower(rel_nfc) LIKE ?",
            (r["id"], folder_like)))
        if owned:
            continue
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

    반환: {count, bytes, companions, named_faces, protected_skipped, gone_skipped, edited_count, raw_count,
           info_only_here_count, confirm_token, ids}
    - 보호(★5·xmp 파싱 실패)는 count 에서 빠지고 protected_skipped 로만 센다(P2).
    - 토큰은 meta 에 보관(서버 재시작에도 유효). 이동 때 같은 범위로 다시 계산해 맞아야 옮긴다.
    """
    rows = _drop_rows(db, scope)
    named_db = _named_face_ids(db)
    movable, tokened = [], []
    protected = gone = 0
    out = {"count": 0, "bytes": 0, "companions": 0, "named_faces": 0, "protected_skipped": 0,
           "gone_skipped": 0, "edited_count": 0, "raw_count": 0, "info_only_here_count": 0}
    facts: dict[int, _XmpFacts] = {}
    extras: dict[int, set] = {}                         # F10·F12: 이 항목에 딸린 RAW·편집본·라이브 역할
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
        if any(f["role"] == "raw" for f in files):
            out["raw_count"] += 1
        extras[r["id"]] = {f["role"] for f in files if f["role"] in ("raw", "edit", "live")}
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
    keeper_info: dict[int, tuple[bool, set]] = {}

    def info_of(iid: int) -> tuple[bool, set]:
        """(xmp 정보 또는 라이브 있음, RAW·편집본 역할 집합)"""
        if iid not in keeper_info:
            row = c.execute("SELECT i.*, NULL AS d_size, NULL AS d_mtime, NULL AS d_at FROM items i WHERE id=?",
                            (iid,)).fetchone()
            if row is None:
                keeper_info[iid] = (False, set())
            else:
                files = _bundle_files(db, root, row, live=False)
                keeper_info[iid] = (_xmp_facts(root, files).has_info or any(f["role"] == "live" for f in files),
                                    {f["role"] for f in files if f["role"] in ("raw", "edit", "live")})
        return keeper_info[iid]

    for iid in movable_ids:
        mine_extra = extras.get(iid, set())
        if not facts[iid].has_info and not mine_extra:
            continue
        for mem in dup_members.values():
            if iid not in mem:
                continue
            keepers = [m for m in mem if m not in movable_ids and m not in moved]
            if not keepers:
                continue
            ki = [info_of(k) for k in keepers]
            lost_info = facts[iid].has_info and not any(h for h, _ in ki)
            lost_extra = bool(mine_extra - set().union(*(e for _, e in ki)))   # F10·F12: RAW·편집본·라이브가 이 사본에만
            if lost_info or lost_extra:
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


@_serialized
def move_batch(db: TidyDB, root, confirm_token: str) -> MoveResult:
    """바구니를 `_삭제예정/<rel>` 로 옮긴다. 묶음 전체 거부는 MoveRejected, 항목별 제외는 result.skipped.

    휴지 폴더는 옮길 것이 확정된 뒤(① intent 직전)에만 만든다 — 바구니 열기·토큰 거부·전부 제외 때는 안 만듦.
    """
    root = str(root)
    c = db.conn()
    rec = db.get_meta(f"basket_token:{confirm_token}") if confirm_token else None
    if rec is None:
        raise MoveRejected("token", "확인 토큰이 맞지 않습니다, 바구니를 다시 여세요")
    scope = json.loads(rec).get("scope")
    rows_all = _drop_rows(db, scope)
    tokened = [r for r in rows_all if not r["gone"] and not _db_protected(r)]
    if _token_of(root, tokened) != confirm_token:
        raise MoveRejected("token_changed", "확인 뒤 바구니 내용이 바뀌었습니다, 다시 확인하세요")

    res = MoveResult(batch=None)
    root_dev = _dev_of(root)
    troot = trash_root(root)
    if os.path.lexists(troot) and _dev_of(str(troot)) != root_dev:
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
    moved_done = {x[0] for x in c.execute(MOVED_IDS_SQL)}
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

    # --- 휴지 폴더: 실제 이동 직전에 만든다(없었으면) + 볼륨 확인
    made_troot = False
    if not os.path.lexists(troot):
        try:
            troot.mkdir()
            made_troot = True
        except FileExistsError:
            pass
    if _dev_of(str(troot)) != root_dev:
        if made_troot:
            try:
                os.rmdir(troot)                            # 빈 폴더만 지워짐
            except OSError:
                pass
        raise MoveRejected("volume", f"{config.TRASH_DIRNAME} 가 다른 볼륨에 있습니다")

    # --- ① intent 커밋 + 매니페스트 (mtime_ns 도 기록 — reconcile 이 "원위치에 같은 파일" 판정에 씀, F4)
    for _, files in plan:
        for f in files:
            try:
                f["mtime"] = os.lstat(_abs(root, f["rel"])).st_mtime_ns
            except OSError:
                f["mtime"] = None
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
                                "size": f["size"], "mtime": f.get("mtime")} for f in files]} for iid, files in plan],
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
            # done 커밋 전에 목적지 폴더 엔트리를 디스크까지(P5 ③): 커밋된 done 은 파일이 실제로 거기 있다는 뜻
            for d in sorted({os.path.dirname(os.path.join(str(troot), f["dst"])) for f in files}):
                fullfsync_dir(d)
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
                res.warnings.append(f"되돌리기까지 실패, 다음 시작 때 점검: {rows_by_id[iid]['rel']}")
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
#
# 매니페스트 "undo" 기록: {id, at, how(db|manifest), state(intent|done), files:[{dst, src, restored_to}]}.
# 옮기기 전에 state=intent 로 먼저 남기고(fsync), 끝나면 실제로 옮긴 파일만 state=done 으로 바꾼다.
# 중간에 죽으면 reconcile / 다음 undo_from_manifest 가 파일 상태로 확정한다(state 없는 옛 기록 = done).


def _entry_done(u: dict) -> bool:
    return u.get("state", "done") == "done"


def _update_manifest_state(man: dict) -> None:
    restored = {f["dst"] for u in man.get("undo", []) if _entry_done(u) for f in u.get("files", [])}
    if not restored:
        return
    all_dst = {f["dst"] for b in man.get("bundles", []) if b.get("status") == "done" for f in b["files"]}
    man["state"] = "undone" if all_dst and all_dst <= restored else "partially_undone"


def _settle_pending(root: str, man: dict) -> bool:
    """intent 상태 되돌리기 기록을 파일 상태로 확정: dst 가 없고 restored_to 에 있으면 되돌려진 것. 바뀌면 True."""
    out, changed = [], False
    for u in man.get("undo", []):
        if _entry_done(u):
            out.append(u)
            continue
        changed = True
        files = [f for f in u.get("files", [])
                 if not os.path.lexists(_abs(root, f["dst"])) and os.path.lexists(_abs(root, f["restored_to"]))]
        if files:
            out.append(dict(u, state="done", files=files, settled=True))
    if changed:
        man["undo"] = out
        _update_manifest_state(man)
    return changed


def _restore_bundles(root: str, bundles: list[dict], res: UndoResult, mpath: Path | None = None,
                     how: str = "db") -> tuple[list[dict], str | None]:
    """bundles = [{item_id, files:[{src, dst, size, role?, row?}]}] (dst 는 루트 기준 `_삭제예정/...`).

    - 대표 파일(role=rep)이 휴지 쪽에 없으면(캡틴이 비움·크기 다름) 그 묶음은 건너뛰고 경고(결정 유지).
    - 원위치에 같은 이름(대소문자 무시·NFC)이 있으면 묶음 전체에 같은 접미사.
    - 옮기기 전에 매니페스트(mpath)에 intent 기록. 반환 = (되돌린 묶음 기록들, intent 기록 id).
    """
    plans = []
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
        rep_missing = [f for f in missing if f.get("role") == "rep"]
        if rep_missing:
            left = [f["dst"] for f in b["files"] if f.get("role") != "rep" and os.path.lexists(_abs(root, f["dst"]))]
            if left:                                       # F18: 남은 동반 경로를 알려 줘야 비우기 전에 옮길 수 있다
                res.warnings.append(
                    f"대표 사진이 {config.TRASH_DIRNAME} 에 없어 되돌리지 않음(대표 파일: {rep_missing[0]['dst']}). "
                    f"아직 남은 파일: {', '.join(left)}")
            else:
                res.warnings.append(
                    f"대표 파일이 휴지 쪽에 없어 이 묶음은 되돌리지 않음(결정 유지): {rep_missing[0]['dst']}")
            continue
        if not present:
            continue
        srcs = [f["src"] for f in present]
        try:
            n = _pick_suffix(srcs, taken, root)
        except OSError as e:
            res.failed.append({"item_id": b["item_id"], "error": str(e)})
            continue
        plans.append((b, present, _reserve(srcs, n, taken), n))
    if not plans:
        return [], None

    entry_id = None
    if mpath is not None and mpath.exists():
        try:
            man = _read_json(mpath)
            _settle_pending(root, man)
            entry_id = secrets.token_hex(4)
            man.setdefault("undo", []).append({
                "id": entry_id, "at": int(time.time()), "how": how, "state": "intent",
                "files": [{"dst": f["dst"], "src": f["src"], "restored_to": t}
                          for _, present, targets, _ in plans for f, t in zip(present, targets)]})
            _write_json_atomic(mpath, man)
        except (OSError, ValueError) as e:
            entry_id = None
            res.warnings.append(f"매니페스트에 되돌리기 의도 기록 실패: {e}")

    done_records = []
    dirs: set[str] = set()
    for b, present, targets, n in plans:
        pairs = [(f["dst"], t) for f, t in zip(present, targets)]
        ok, err, rolled = _move_bundle(root, root, pairs)
        if not ok:
            res.failed.append({"item_id": b["item_id"], "error": err, "rolled_back": rolled})
            continue
        dirs.update(os.path.dirname(_abs(root, t)) for t in targets)
        rec = {"item_id": b["item_id"], "suffixed": n is not None,
               "files": [{"dst": f["dst"], "src": f["src"], "restored_to": t} for f, t in zip(present, targets)],
               "rows": [f.get("row") for f in present]}
        done_records.append(rec)
        res.restored += 1
        res.restored_files += len(present)
        res.items.append({k: rec[k] for k in ("item_id", "suffixed", "files")})
    for d in sorted(dirs | {root}):
        fullfsync_dir(d)
    return done_records, entry_id


def _close_left_behind(tx, root: str, item_id: int, batch: str, now: int, warnings: list[str],
                       dsts: set[str] | None = None) -> int:
    """대표가 원위치로 돌아왔는데 휴지 쪽에 없는(또는 다른 파일이 된) 동반 파일의 moves 행을 닫는다(F14).

    닫지 않으면 그 항목이 moves done 으로 남아 후보·바구니·xmp 쓰기에서 영영 빠진다.
    dsts 가 주어지면 그 dst 중에서, 없으면 이 묶음·항목의 done 행 전부 중에서 — 어느 쪽이든 dst 가 휴지 쪽에
    실제로 없는 것만 닫는다(F15: 크기만 달라 남은 파일을 기록 없이 잃지 않게).
    """
    rows = tx.execute("SELECT id, dst FROM moves WHERE batch=? AND item_id=? AND state='done'",
                      (batch, item_id)).fetchall()
    n = 0
    for r in rows:
        if dsts is not None and r["dst"] not in dsts:
            continue
        if os.path.lexists(_abs(root, r["dst"])):         # 휴지 쪽에 남아 있으면(크기만 다른 것 포함) 닫지 않는다(F15)
            continue
        tx.execute("UPDATE moves SET state='undone', at=? WHERE id=?", (now, r["id"]))
        warnings.append(f"동반 파일이 휴지 쪽에 없어 함께 되돌리지 못함(사진은 되돌림): {r['dst']}")
        n += 1
    return n


def _rep_undone(c, batch: str, item_id: int, roles: dict) -> bool:
    """이 묶음·항목의 대표 행이 이미 undone 인가(대표만 되돌려지고 동반 행이 done 으로 남은 옛 상태 감지)."""
    for m in c.execute("SELECT m.src, m.dst, i.rel_nfc FROM moves m LEFT JOIN items i ON i.id=m.item_id "
                       "WHERE m.batch=? AND m.item_id=? AND m.state='undone'", (batch, item_id)):
        role = roles.get(m["dst"])
        if role == "rep" or (role is None and m["rel_nfc"] is not None and ckey(m["src"]) == ckey(m["rel_nfc"])):
            return True
    return False


def _restore_left_companions(db: TidyDB, root: str, keys: dict[tuple[str, int], set[int]], now: int,
                             warnings: list[str]) -> int:
    """F15: 대표만 원위치로 돌아오고(Finder 등) 동반(MOV·xmp)은 휴지 쪽에 남은 묶음 → 동반도 원위치로 되돌린다.

    같은 이름이 있으면 묶음 단위 접미사 규칙(_pick_suffix), 이동은 RENAME_EXCL(덮어쓰기 불가).
    실패하면 경고만 — 행은 done 으로 남지만 대표가 원위치라 항목은 숨지 않는다(MOVED_IDS_SQL).
    F17: keys = {(batch, item_id): 옮겨도 되는 moves 행 id 집합} — 크기 검사를 통과한 행만 옮긴다(묶음 전체 X).
    """
    if not keys:
        return 0
    c = db.conn()
    n = 0
    for (batch, iid), ok_ids in sorted(keys.items()):
        rows = [r for r in c.execute("SELECT id, src, dst FROM moves WHERE batch=? AND item_id=? AND state='done'",
                                     (batch, iid)).fetchall()
                if r["id"] in ok_ids and os.path.lexists(_abs(root, r["dst"]))]
        if not rows:
            continue
        srcs = [r["src"] for r in rows]
        moved: list[tuple] = []
        err = None
        try:
            k = _pick_suffix(srcs, {}, root)
            targets = _reserve(srcs, k, {})
            for r, t in zip(rows, targets):
                os.makedirs(os.path.dirname(_abs(root, t)) or root, exist_ok=True)
                _rename_excl(_abs(root, r["dst"]), _abs(root, t))
                moved.append((r, t))
        except OSError as e:
            err = e
        for d in {os.path.dirname(_abs(root, t)) or root for _, t in moved}:
            fullfsync_dir(d)                                 # F16: 옮긴 결과(디렉터리 엔트리)를 디스크에
        for r, t in moved:
            if t != r["src"]:                                # F16: 같은 이름 때문에 (tidy-N) — 대표와 짝 이름이 갈라짐
                warnings.append(f"짝 이름이 갈라짐: 원래 {r['src']} → {t}, 이름 확인")
        if moved:
            with db.transaction() as tx:
                for r, t in moved:
                    tx.execute("UPDATE moves SET state='undone', at=? WHERE id=?", (now, r["id"]))
                _apply_restored_rel(tx, iid, [{"src": r["src"], "restored_to": t} for r, t in moved], warnings)
            n += len(moved)
        if err is not None:
            done_ids = {m[0]["id"] for m in moved}
            left = [r["dst"] for r in rows if r["id"] not in done_ids]
            warnings.append(f"동반 파일(MOV/xmp)이 아직 {config.TRASH_DIRNAME} 에 있음 — 기록 탭에서 이 묶음 되돌리기: "
                            f"{', '.join(left)} ({err})")
    return n


def _prune_empty_trash_dirs(root: str, records: list[dict]) -> None:
    """되돌린 파일이 있던 `_삭제예정/` 안 폴더 중 빈 것만 지운다(os.rmdir — 비어 있을 때만 성공).
    휴지 폴더 자체와 `.batches` 는 남긴다(F4)."""
    troot = os.path.realpath(str(trash_root(root)))
    keep = {troot, os.path.realpath(str(batches_dir(root)))}
    dirs: set[str] = set()
    for rec in records:
        for f in rec.get("files", []):
            d = os.path.dirname(os.path.realpath(_abs(root, f["dst"])))
            while d.startswith(troot + os.sep) and d not in keep:
                dirs.add(d)
                d = os.path.dirname(d)
    for d in sorted(dirs, key=lambda x: -x.count(os.sep)):     # 깊은 것부터
        try:
            os.rmdir(d)
        except OSError:
            pass                                                # 비어 있지 않음·없음 — 그대로


def _finish_undo(mpath: Path, entry_id: str | None, records: list[dict], how: str) -> None:
    """intent 기록을 실제로 옮긴 파일만 담은 done 기록으로 바꾼다."""
    if not mpath.exists():
        return
    man = _read_json(mpath)
    undo = [u for u in man.get("undo", []) if entry_id is None or u.get("id") != entry_id]
    if records:
        undo.append({"id": entry_id or secrets.token_hex(4), "at": int(time.time()), "how": how, "state": "done",
                     "files": [f for r in records for f in r["files"]]})
    man["undo"] = undo
    _update_manifest_state(man)
    _write_json_atomic(mpath, man)


def _apply_restored_rel(tx, item_id: int, files: list[dict], warnings: list[str]) -> None:
    """접미사를 붙여 되돌린 파일은 items.rel/rel_nfc(대표)·companions.rel/rel_nfc(동반)를 실제 경로로."""
    for f in files:
        src, to = f["src"], f["restored_to"]
        if src == to:
            continue
        try:
            n = tx.execute("UPDATE items SET rel=?, rel_nfc=? WHERE id=? AND rel_nfc=?",
                           (to, nfc(to), item_id, nfc(src))).rowcount
            if not n:
                tx.execute("UPDATE companions SET rel=?, rel_nfc=? WHERE item_id=? AND rel_nfc=?",
                           (to, nfc(to), item_id, nfc(src)))
        except sqlite3.IntegrityError as e:
            warnings.append(f"되돌린 경로를 DB 에 반영하지 못함(다음 스캔 때 맞춰짐): {to} ({e})")


def _reset_undecided(tx, item_id: int, now: int) -> None:
    tx.execute(
        "INSERT INTO decisions(item_id,state,at,size,mtime) VALUES(?, 'undecided', ?, NULL, NULL) "
        "ON CONFLICT(item_id) DO UPDATE SET state='undecided', at=excluded.at, size=NULL, mtime=NULL",
        (item_id, now))


def _manifest_file_info(mpath: Path, warnings: list[str] | None = None) -> tuple[dict, dict, dict]:
    """매니페스트 -> (dst->size, dst->role, dst->[restored_to,...] (되돌리기 기록 전부, intent 포함))."""
    sizes: dict[str, int | None] = {}
    roles: dict[str, str] = {}
    undo: dict[str, list[str]] = {}
    if not mpath.exists():
        return sizes, roles, undo
    try:
        man = _read_json(mpath)
    except (OSError, ValueError) as e:
        if warnings is not None:
            warnings.append(f"매니페스트를 읽지 못함: {e}")
        return sizes, roles, undo
    for b in man.get("bundles", []):
        for f in b.get("files", []):
            sizes[f["dst"]] = f.get("size")
            if f.get("role"):
                roles[f["dst"]] = f["role"]
    for u in man.get("undo", []):
        for f in u.get("files", []):
            if f.get("restored_to"):
                undo.setdefault(f["dst"], []).append(f["restored_to"])
    return sizes, roles, undo


def _manifest_mtimes(mpath: Path) -> dict:
    """매니페스트 -> dst->mtime_ns (기록된 것만). 옛 매니페스트·읽기 실패면 빈 dict."""
    try:
        man = _read_json(mpath) if mpath.exists() else {}
    except (OSError, ValueError):
        return {}
    return {f["dst"]: f["mtime"] for b in man.get("bundles", []) for f in b.get("files", [])
            if isinstance(f.get("mtime"), int)}


def _same_size(p: str, want) -> bool:
    """want 가 없으면(기록 없음) True. 휴지 쪽 파일이 기록과 크기가 다르면 우리 파일로 보지 않는다(F15 A)."""
    if want is None:
        return True
    try:
        return os.stat(p).st_size == int(want)
    except OSError:
        return False


def _same_mtime(p: str, want) -> bool:
    """want 가 없으면(기록 없음) 크기만으로 판정했던 예전 동작 그대로 True."""
    if want is None:
        return True
    try:
        return abs(os.stat(p).st_mtime_ns - int(want)) <= config.RECONCILE_MTIME_TOL_NS
    except OSError:
        return False


@_serialized
def undo_batch(db: TidyDB, root, batch: str) -> UndoResult:
    """이동 묶음 되돌리기. 되돌린 항목 결정 → 미결정, moves.state → undone."""
    root = str(root)
    res = UndoResult(batch=batch)
    _get_renamex()
    c = db.conn()
    rows = c.execute("SELECT m.*, i.rel_nfc AS item_rel_nfc FROM moves m LEFT JOIN items i ON i.id=m.item_id "
                     "WHERE m.batch=? AND m.state='done' ORDER BY m.id", (batch,)).fetchall()
    if not rows:
        res.warnings.append("되돌릴 이동이 없습니다")
        return res
    root_dev = _dev_of(root)
    by_item: dict[int, list] = {}
    for r in rows:
        by_item.setdefault(r["item_id"], []).append(r)
    mpath = manifest_path(root, batch)
    sizes, roles, _ = _manifest_file_info(mpath, res.warnings)
    bundles = []
    for iid, rs in by_item.items():
        files = []
        for r in rs:
            role = roles.get(r["dst"])
            if role is None:
                role = "rep" if r["item_rel_nfc"] is not None and ckey(r["src"]) == ckey(r["item_rel_nfc"]) else ""
            files.append({"src": r["src"], "dst": r["dst"], "row": r["id"], "size": sizes.get(r["dst"]),
                          "role": role})
        bad = False
        for f in files:
            p = _abs(root, f["dst"])
            if os.path.lexists(p) and _dev_of(p) != root_dev:
                bad = True
        if bad:
            res.failed.append({"item_id": iid, "error": "다른 볼륨"})
            continue
        bundles.append({"item_id": iid, "files": files})
    records, entry_id = _restore_bundles(root, bundles, res, mpath, "db")
    now = int(time.time())
    with db.transaction() as tx:
        for rec in records:
            tx.executemany("UPDATE moves SET state='undone', at=? WHERE id=?", [(now, x) for x in rec["rows"]])
            _reset_undecided(tx, rec["item_id"], now)
            tx.execute("UPDATE items SET gone=0 WHERE id=?", (rec["item_id"],))   # 되돌린 항목은 다시 보임(F4)
            _apply_restored_rel(tx, rec["item_id"], rec["files"], res.warnings)
            mine = [m["dst"] for m in res.missing if m["item_id"] == rec["item_id"]]
            left = {d for d in mine if not os.path.lexists(_abs(root, d))}
            for d in mine:
                if d not in left:                          # F15: 크기만 다름 → done 유지
                    res.warnings.append(f"휴지 쪽에 크기가 다른 파일이 남음(기록 유지, 직접 확인): {d}")
            if left:
                _close_left_behind(tx, root, rec["item_id"], batch, now, res.warnings, left)
    db.fullfsync()
    if records or entry_id:
        try:
            _finish_undo(mpath, entry_id, records, "db")
        except (OSError, ValueError) as e:
            res.warnings.append(f"매니페스트에 되돌리기 기록 실패: {e}")
    _prune_empty_trash_dirs(root, records)
    return res


@_serialized
def undo_from_manifest(root, manifest_file) -> UndoResult:
    """DB 없이 매니페스트만으로 되돌리기(`undo-batch` CLI). DB 는 다음 reconcile 이 맞춘다."""
    root = str(root)
    mpath = Path(manifest_file)
    man = _read_json(mpath)
    res = UndoResult(batch=man.get("batch"))
    _get_renamex()
    if _settle_pending(root, man):
        _write_json_atomic(mpath, man)
    already = {f["dst"] for u in man.get("undo", []) if _entry_done(u) for f in u["files"]}
    bundles = []
    for b in man.get("bundles", []):
        if b.get("status") not in ("done", "intent", "failed"):
            continue                                       # cancelled = 옮기지 않았음
        files = [dict(f) for f in b["files"] if f["dst"] not in already]
        if files:
            bundles.append({"item_id": b["item_id"], "files": files})
    records, entry_id = _restore_bundles(root, bundles, res, mpath, "manifest")
    if records or entry_id:
        _finish_undo(mpath, entry_id, records, "manifest")
    _prune_empty_trash_dirs(root, records)
    return res


# ---------------------------------------------------------------- reconcile


@_serialized
def reconcile(db: TidyDB, root) -> list[dict]:
    """시작 때 호출. moves 의 intent/done 를 파일 시스템과 맞춘다(§4 moves reconcile 표).

    intent(묶음 단위): src 만 → intent 취소(행 삭제) · dst 만 → done · 일부만 옮겨짐(각 파일이 src 만/dst 만)
                       → 옮겨진 것을 원위치로 되돌리고 취소 · 어느 파일이든 둘 다 있음/둘 다 없음 → 경고(무동작).
    done 인데 dst 없음: 매니페스트 되돌리기 기록 위치(restored_to) 또는 원위치(src)에 같은 크기 파일이 있으면
                       "되돌려짐/실제로 안 옮겨짐" → undone + 대표면 결정 미결정(접미사 경로면 rel 갱신).
                       없을 때만 "캡틴이 비움"(info, 묶음별 개수).
    """
    root = str(root)
    out: list[dict] = []
    c = db.conn()
    now = int(time.time())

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
                            message="원위치와 휴지 쪽에 모두 파일이 있음, 아무것도 하지 않음"))
            continue
        if any(not s and not d for _, s, d in states):
            out.append(dict(base, kind="intent_neither", level="warn",
                            message="원위치에도 휴지 쪽에도 파일이 없음, 아무것도 하지 않음"))
            continue
        if all(s for _, s, _ in states):
            with db.transaction() as tx:
                tx.executemany("DELETE FROM moves WHERE id=?", [(r["id"],) for r in rs])
            out.append(dict(base, kind="intent_cancelled", level="info", message="옮기기 전에 멈춤, 의도 취소"))
        elif all(d for _, _, d in states):
            with db.transaction() as tx:
                tx.executemany("UPDATE moves SET state='done', at=? WHERE id=?", [(now, r["id"]) for r in rs])
            out.append(dict(base, kind="intent_completed", level="info", message="이미 옮겨져 있음, 완료로 표시"))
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

    # --- done 인데 dst 없음: 되돌려졌나(같은 크기 파일이 restored_to·src 에) → 아니면 캡틴이 비움
    rows = c.execute(
        "SELECT m.id, m.batch, m.item_id, m.src, m.dst, i.rel_nfc AS item_rel_nfc, i.size AS item_size, "
        "i.mtime AS item_mtime FROM moves m LEFT JOIN items i ON i.id=m.item_id WHERE m.state='done' ORDER BY m.id").fetchall()
    infos: dict[str, tuple[dict, dict, dict]] = {}
    mtimes: dict[str, dict] = {}
    hits: list[tuple] = []                                   # (row, restored_to, via, is_rep)
    orphans: list = []
    stuck: dict[tuple[str, int], set[int]] = {}             # F16: 대표는 undone, 동반은 휴지 쪽에 그대로(done) — F17: 행 id 단위
    size_skip: list = []                                     # F17: 크기가 달라 그대로 둔 동반 행
    emptied: dict[str, int] = {}
    for r in rows:
        b = r["batch"]
        if b not in infos:
            infos[b] = _manifest_file_info(manifest_path(root, b))
            mtimes[b] = _manifest_mtimes(manifest_path(root, b))
        sizes, roles, undo = infos[b]
        role = roles.get(r["dst"])
        is_rep = (role == "rep") if role else (
            r["item_rel_nfc"] is not None and ckey(r["src"]) == ckey(r["item_rel_nfc"]))
        if os.path.lexists(_abs(root, r["dst"])):
            # F16: 옛 DB·되돌리기 실패(B3)로 대표만 undone 인 묶음 → 동반도 원위치로. 크기가 다르면(F15 A) 건드리지 않음
            if not is_rep and _rep_undone(c, b, r["item_id"], roles):
                if _same_size(_abs(root, r["dst"]), sizes.get(r["dst"])):
                    stuck.setdefault((b, r["item_id"]), set()).add(r["id"])
                else:
                    size_skip.append(r)
            continue
        size = sizes.get(r["dst"])
        mt = mtimes[b].get(r["dst"])
        cp = None
        if not is_rep and size is None:
            cp = c.execute("SELECT size FROM companions WHERE item_id=? AND rel_nfc=?",
                           (r["item_id"], nfc(r["src"]))).fetchone()
        if size is None:
            size = r["item_size"] if is_rep else (cp["size"] if cp is not None else None)
        # 매니페스트에 mtime 이 없으면(옛 매니페스트) DB 값으로 대신하지 않고 mtime 비교 생략(F5 — 예전 동작)
        hit = None
        if size is not None:
            for t, via in [(t, "manifest") for t in undo.get(r["dst"], [])] + [(r["src"], "src")]:
                p = _abs(root, t)
                try:
                    # 같은 크기 + (기록이 있으면) 같은 mtime 이어야 "되돌려진 같은 파일" — 아니면 캡틴이 비움(F4)
                    if os.path.isfile(p) and os.stat(p).st_size == size and _same_mtime(p, mt):
                        hit = (t, via)
                        break
                except OSError:
                    continue
        if hit:
            hits.append((r, hit[0], hit[1], is_rep))
        elif not is_rep and _rep_undone(c, r["batch"], r["item_id"], roles):
            orphans.append(r)                                # F14: 예전에 대표만 되돌려져 남은 동반 행
        elif is_rep and (left := [m["dst"] for m in c.execute(
                "SELECT dst FROM moves WHERE batch=? AND item_id=? AND state='done' AND id<>?",
                (b, r["item_id"], r["id"])) if os.path.lexists(_abs(root, m["dst"]))]):
            # F18: 사진만 휴지 쪽에서 다른 폴더로 꺼냄 — 동반(xmp·MOV)이 남았는데 "비움"이라 하면 비울 때 사라진다
            out.append({"kind": "companion_left_behind_rep_missing", "level": "warn", "batch": b,
                        "item_id": r["item_id"], "files": [{"src": r["src"], "dst": d} for d in left],
                        "message": f"사진이 {config.TRASH_DIRNAME} 에서 다른 곳으로 옮겨졌는데 함께 옮겼던 파일이 "
                                   f"아직 {config.TRASH_DIRNAME} 에 있어요: {', '.join(left)}. 비우기 전에 사진 옆으로 옮기세요."})
        else:
            emptied[b] = emptied.get(b, 0) + 1
    if orphans:
        warns0: list[str] = []
        with db.transaction() as tx:
            for r in orphans:
                _close_left_behind(tx, root, r["item_id"], r["batch"], now, warns0, {r["dst"]})
        for w in warns0:
            out.append({"kind": "companion_left_behind", "level": "warn", "message": w})
    warns: list[str] = []
    if hits:
        with db.transaction() as tx:
            for r, to, _, is_rep in hits:
                tx.execute("UPDATE moves SET state='undone', at=? WHERE id=?", (now, r["id"]))
                if is_rep:
                    _reset_undecided(tx, r["item_id"], now)
                    tx.execute("UPDATE items SET gone=0 WHERE id=?", (r["item_id"],))
                _apply_restored_rel(tx, r["item_id"], [{"src": r["src"], "restored_to": to}], warns)
            # F14: 대표가 돌아온 묶음의 남은 동반 행(휴지 쪽에 없음)도 닫는다 — 안 그러면 항목이 영구히 숨는다
            for r, _, _, is_rep in hits:
                if is_rep:
                    k = _close_left_behind(tx, root, r["item_id"], r["batch"], now, warns)
                    if k:
                        emptied[r["batch"]] = max(0, emptied.get(r["batch"], 0) - k)
        # F17: 방금 대표가 돌아온 묶음 — 휴지 쪽에 남은 동반 done 행도 크기 검사를 통과한 것만
        for r, _, _, is_rep in hits:
            if not is_rep:
                continue
            b = r["batch"]
            sizes, _, _ = infos[b]
            for m in c.execute("SELECT id, item_id, src, dst FROM moves WHERE batch=? AND item_id=? AND state='done'",
                               (b, r["item_id"])).fetchall():
                if not os.path.lexists(_abs(root, m["dst"])):
                    continue
                if _same_size(_abs(root, m["dst"]), sizes.get(m["dst"])):
                    stuck.setdefault((b, r["item_id"]), set()).add(m["id"])
                else:
                    size_skip.append(m)
        counts: dict[tuple[str, str], int] = {}
        for r, _, via, _ in hits:
            counts[(r["batch"], via)] = counts.get((r["batch"], via), 0) + 1
        for (b, via), n in sorted(counts.items()):
            if via == "manifest":
                out.append({"kind": "manifest_undo_applied", "level": "info", "batch": b, "count": n,
                            "message": "매니페스트에 기록된 되돌리기를 DB 에 반영"})
            else:
                out.append({"kind": "restored_detected", "level": "info", "batch": b, "count": n,
                            "message": "휴지 쪽엔 없고 원위치에 같은 크기 파일이 있음, 되돌려진 것으로 보고 미결정으로"})
    # F17: 대표가 다른(새) 묶음에서 다시 휴지 쪽이면(MOVED_IDS_SQL) 옛 묶음 동반을 원위치로 꺼내지 않는다
    if stuck or size_skip:
        moved_now = {x[0] for x in c.execute(MOVED_IDS_SQL)}
        stuck = {k: v for k, v in stuck.items() if k[1] not in moved_now}
        size_skip = [m for m in size_skip if m["item_id"] not in moved_now]
    for m in size_skip:
        warns.append(f"동반 파일(MOV/xmp)이 아직 {config.TRASH_DIRNAME} 에 있음 — 기록과 크기가 달라 그대로 둠: {m['dst']}")
    _restore_left_companions(db, root, stuck, now, warns)
    for w in warns:
        kind = ("companion_left_behind" if w.startswith("동반 파일이")
                else "companion_still_in_trash" if w.startswith("동반 파일(")
                else "companion_restored_renamed" if w.startswith("짝 이름이 갈라짐") else "rel_update_failed")
        out.append({"kind": kind, "level": "warn", "message": w})
    for b, n in sorted(emptied.items()):
        if not n:
            continue
        out.append({"kind": "emptied", "level": "info", "batch": b, "count": n,
                    "message": "캡틴이 비움(휴지 쪽에 없음), 오류 아님"})
    db.fullfsync()
    return out


def list_batches(db: TidyDB) -> list[dict]:
    """기록 탭용: 이동 묶음별 요약."""
    return [dict(r) for r in db.conn().execute(
        "SELECT batch, state, COUNT(DISTINCT item_id) AS items, COUNT(*) AS files, MAX(at) AS at "
        "FROM moves GROUP BY batch, state ORDER BY at DESC")]
