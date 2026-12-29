"""환경 점검: 루트 거부 규칙 · 파일시스템 종류 · 쓰기/rename 시험 · 여유 공간 · LOCK · 중첩 루트
(plan P9 · §5.1 · §12.7 · §13)."""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import plistlib
import shutil
import socket
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import config

# ---------------------------------------------------------------- 파일시스템 종류


class _Statfs(ctypes.Structure):
    """macOS arm64/x86_64 (64비트 inode) struct statfs."""
    _fields_ = [
        ("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64), ("f_bfree", ctypes.c_uint64), ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64), ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2), ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32), ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024), ("f_mntfromname", ctypes.c_char * 1024),
        ("f_reserved", ctypes.c_uint32 * 8),
    ]


def fs_type_ctypes(path: str) -> str | None:
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
        st = _Statfs()
        if libc.statfs(os.fsencode(path), ctypes.byref(st)) != 0:
            return None
        return st.f_fstypename.decode("utf-8", "replace").lower() or None
    except (OSError, AttributeError, ValueError):
        return None


def fs_type_diskutil(path: str) -> str | None:
    """ctypes 가 실패했을 때 대체: `diskutil info -plist <경로>` 의 FilesystemType."""
    try:
        out = subprocess.run(["diskutil", "info", "-plist", path], capture_output=True, timeout=15)
        if out.returncode != 0:
            return None
        info = plistlib.loads(out.stdout)
        t = info.get("FilesystemType") or info.get("FilesystemName") or ""
        return str(t).lower() or None
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        return None


def fs_type(path: str) -> str | None:
    return fs_type_ctypes(path) or fs_type_diskutil(path)


# ---------------------------------------------------------------- 루트 거부 규칙 (§12.7 §13)


@dataclass
class RootCheck:
    status: str                  # ok | confirm | reject
    reason: str = ""
    real: str = ""


def check_root(path: str, home: str | None = None) -> RootCheck:
    """reject: iCloud(Mobile Documents/CloudDocs) · .photoslibrary · ~/Library 아래 · 홈 자체.
    confirm: /Volumes 밖(확인 한 번)."""
    try:
        real = os.path.realpath(path)
    except OSError:
        return RootCheck("reject", "경로를 확인할 수 없음", path)
    if not os.path.isdir(real):
        return RootCheck("reject", "폴더가 아님" if os.path.exists(real)
                         else "폴더가 없습니다 — 하드가 연결되어 있는지 확인하세요", real)
    home = os.path.realpath(home or os.path.expanduser("~"))
    parts = [unicodedata.normalize("NFC", p) for p in Path(real).parts]
    if real == home:
        return RootCheck("reject", "홈 폴더 자체는 루트로 쓸 수 없음", real)
    for bad in config.REJECT_PATH_PARTS:
        if bad in parts:
            return RootCheck("reject", f"iCloud 동기화 경로({bad}) 는 루트로 쓸 수 없음", real)
    for p in parts:
        if p.lower().endswith(config.REJECT_SUFFIXES):
            return RootCheck("reject", "사진 앱 라이브러리(.photoslibrary) 는 루트로 쓸 수 없음", real)
    if config.HOME_LIBRARY_REJECT:
        lib = os.path.join(home, "Library")
        if real == lib or real.startswith(lib + os.sep):
            return RootCheck("reject", "홈의 Library 아래는 루트로 쓸 수 없음", real)
    vol = config.VOLUMES_PREFIX
    if not (real == vol or real.startswith(vol + os.sep)):
        return RootCheck("confirm", "외장 볼륨(/Volumes) 밖의 폴더입니다 — 맞는지 한 번 확인하세요", real)
    return RootCheck("ok", "", real)


# ---------------------------------------------------------------- 쓰기 · rename 시험


def write_rename_test(root: str) -> tuple[bool, str]:
    """루트에 임시 파일을 만들어 쓰고 rename 한 뒤 정리. (성공 여부, 메시지)"""
    a = os.path.join(root, f".phototidy-wtest-{os.getpid()}.tmp")
    b = os.path.join(root, f".phototidy-wtest-{os.getpid()}.renamed")
    try:
        with open(a, "wb") as f:
            f.write(b"phototidy")
            f.flush()
            os.fsync(f.fileno())
        os.rename(a, b)
        with open(b, "rb") as f:
            if f.read() != b"phototidy":
                return False, "쓴 내용이 다르게 읽힘"
        return True, ""
    except OSError as e:
        return False, f"쓰기/이름 바꾸기 시험 실패: {e.strerror or e}"
    finally:
        for p in (a, b):
            try:
                os.unlink(p)
            except OSError:
                pass


# ---------------------------------------------------------------- 중첩 루트


def has_record(d: str, require_db: bool = True) -> bool:
    """`d/_organizer` 가 있고(require_db 면 그 안에 DB 파일까지) — 실제 분석 기록이 있는 곳."""
    org = os.path.join(d, config.ORGANIZER_DIRNAME)
    if not os.path.isdir(org):
        return False
    return not require_db or os.path.isfile(os.path.join(org, config.DB_FILENAME))


def find_nested_roots(root: str, depth: int | None = None, require_db: bool = False) -> dict[str, list[str]]:
    """조상(상위 폴더) 중 `_organizer` 가 있는 곳과, 자손 중 `_organizer` 가 있는 곳(상대경로).
    require_db=True 면 `_organizer` 안에 DB 가 있는(실제로 분석한) 곳만(F6)."""
    depth = config.NESTED_SCAN_DEPTH if depth is None else depth
    real = os.path.realpath(root)
    ancestors = []
    cur = os.path.dirname(real)
    while cur and cur != os.path.dirname(cur):
        if has_record(cur, require_db):
            ancestors.append(cur)
        cur = os.path.dirname(cur)
    descendants: list[str] = []

    def walk(d: str, level: int) -> None:
        if level > depth:
            return
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return
        for n in names:
            p = os.path.join(d, n)
            if n == config.ORGANIZER_DIRNAME:
                if d != real and has_record(d, require_db):
                    descendants.append(os.path.relpath(d, real))
                continue
            if n.startswith(".") or n == config.TRASH_DIRNAME or not os.path.isdir(p) or os.path.islink(p):
                continue
            walk(p, level + 1)

    walk(real, 0)
    return {"ancestors": ancestors, "descendants": descendants}


# ---------------------------------------------------------------- LOCK (P9)


@dataclass
class LockResult:
    status: str                  # acquired | taken_over | busy | other_host
    info: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("acquired", "taken_over")


def lock_path(root: str) -> Path:
    return Path(root) / config.ORGANIZER_DIRNAME / config.LOCK_FILENAME


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_lock(root: str) -> dict | None:
    try:
        return json.loads(lock_path(root).read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _write_lock_file(p: Path, exclusive: bool) -> bool:
    data = json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "time": int(time.time())})
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    try:
        fd = os.open(str(p), flags, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return True


def acquire_lock(root: str, force: bool = False) -> LockResult:
    """`_organizer/LOCK`(pid·호스트·시각). 같은 호스트의 살아 있는 다른 pid -> busy,
    죽은 pid -> 인수, 다른 호스트 -> other_host(force=True 면 그래도 인수)."""
    p = lock_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    if _write_lock_file(p, exclusive=True):
        return LockResult("acquired")
    info = read_lock(root)
    me, host = os.getpid(), socket.gethostname()
    if not info or not isinstance(info.get("pid"), int):
        _write_lock_file(p, exclusive=False)               # 깨진 LOCK -> 인수
        return LockResult("taken_over", {"reason": "unreadable"})
    if info.get("host") == host:
        if info["pid"] == me:
            return LockResult("acquired", info)
        if _pid_alive(info["pid"]):
            return LockResult("busy", info)
        _write_lock_file(p, exclusive=False)
        return LockResult("taken_over", info)
    if force:
        _write_lock_file(p, exclusive=False)
        return LockResult("taken_over", info)
    return LockResult("other_host", info)


def release_lock(root: str) -> bool:
    """내 LOCK 일 때만 지움."""
    info = read_lock(root)
    if info and info.get("pid") == os.getpid() and info.get("host") == socket.gethostname():
        try:
            lock_path(root).unlink()
            return True
        except OSError:
            return False
    return False


# ---------------------------------------------------------------- 종합


@dataclass
class PreflightResult:
    root: str
    ok: bool = True
    fs: str | None = None
    writable: bool = False
    free_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    needs_confirm: list[str] = field(default_factory=list)
    nested: dict = field(default_factory=dict)
    lock: dict | None = None

    def to_dict(self) -> dict:
        return {
            "root": self.root, "ok": self.ok, "fs": self.fs, "writable": self.writable,
            "free_bytes": self.free_bytes, "errors": self.errors, "warnings": self.warnings,
            "needs_confirm": self.needs_confirm, "nested": self.nested, "lock": self.lock,
        }


def run_preflight(root: str, confirm_outside_volumes: bool = False, home: str | None = None) -> PreflightResult:
    """루트 점검 한 번 (LOCK 은 잡지 않고 상태만 보고). ok=False 면 시작 불가."""
    rc = check_root(root, home=home)
    res = PreflightResult(root=rc.real or root)
    if rc.status == "reject":
        res.ok = False
        res.errors.append(rc.reason)
        return res
    if rc.status == "confirm":
        if confirm_outside_volumes:
            res.warnings.append(rc.reason)
        else:
            res.needs_confirm.append(rc.reason)
            res.ok = False
    real = rc.real

    res.fs = fs_type(real)
    if res.fs is None:
        res.warnings.append("파일시스템 종류를 확인하지 못함")
    elif any(x in res.fs for x in config.FS_ABORT):
        res.ok = False
        res.errors.append(f"파일시스템이 {res.fs} 입니다 — 이름 바꾸기·되돌리기가 안전하지 않아 중단합니다")
    elif res.fs in config.FS_WARN:
        res.warnings.append(f"파일시스템이 {res.fs} 입니다 — 동반 파일(._*) 처리가 달라 주의가 필요합니다")
    elif res.fs not in config.FS_PREFERRED:
        res.warnings.append(f"알 수 없는 파일시스템({res.fs})")

    ok, msg = write_rename_test(real)
    res.writable = ok
    if not ok:
        res.ok = False
        res.errors.append(msg)

    try:
        res.free_bytes = shutil.disk_usage(real).free
    except OSError:
        res.free_bytes = 0
        res.warnings.append("여유 공간을 확인하지 못함")
    else:
        # F6: 50MB 미만만 시작 불가. 그 위로 부족하면 썸네일 예상 용량을 알려 주는 경고만.
        if res.free_bytes < config.FREE_BLOCK_BYTES:
            res.ok = False
            res.errors.append(f"여유 공간이 너무 적음({res.free_bytes // 1024 ** 2} MB) — 분석 기록을 쓸 자리가 없습니다")
        elif res.free_bytes < config.FREE_WARN_BYTES:
            per_k = config.THUMB_EST_BYTES * 1000 // 1_000_000
            res.warnings.append(f"여유 공간 {res.free_bytes // 1024 ** 2} MB — 썸네일이 사진 1,000장에 약 {per_k} MB 를 씁니다")

    res.nested = find_nested_roots(real, require_db=True)
    if res.nested["ancestors"]:
        res.warnings.append(f"상위 폴더에 이미 _organizer 가 있음: {res.nested['ancestors'][0]} — 그 폴더를 루트로 쓰길 권함")
    if res.nested["descendants"]:
        res.warnings.append(f"하위 폴더에 _organizer 가 있음: {res.nested['descendants'][0]} — 이 루트가 더 상위라면 기록이 둘로 나뉨")

    info = read_lock(real)
    if info:
        res.lock = info
        host = socket.gethostname()
        if info.get("host") != host:
            res.needs_confirm.append(f"다른 맥({info.get('host')})에서 사용 중일 수 있음 (LOCK {info.get('time')})")
        elif info.get("pid") != os.getpid() and _pid_alive(info.get("pid", 0)):
            res.ok = False
            res.errors.append(f"이미 실행 중인 phototidy 가 있음 (pid {info.get('pid')})")
    if res.needs_confirm:
        res.ok = False
    return res
