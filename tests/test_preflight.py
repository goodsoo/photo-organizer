import json
import os
import socket
import subprocess
import sys

import pytest

from phototidy import config, preflight
from phototidy.preflight import (acquire_lock, check_root, find_nested_roots, fs_type, read_lock, release_lock,
                                 run_preflight, write_rename_test)


def test_fs_type_detected(tmp_path):
    t = preflight.fs_type_ctypes(str(tmp_path))
    assert t in ("apfs", "hfs", "tmpfs", "msdos", "exfat") or isinstance(t, str)
    assert fs_type(str(tmp_path)) == t


def test_fs_type_diskutil_fallback_runs(tmp_path):
    t = preflight.fs_type_diskutil(str(tmp_path))
    assert t is None or isinstance(t, str)


# ------------------------------------------------------------------ 루트 거부

def test_reject_rules(tmp_path):
    home = tmp_path / "home"
    (home / "Library" / "Photos").mkdir(parents=True)
    (home / "Documents").mkdir()
    icloud = tmp_path / "Library2" / "Mobile Documents" / "com~apple~CloudDocs" / "사진"
    icloud.mkdir(parents=True)
    lib = tmp_path / "x.photoslibrary"
    lib.mkdir()
    h = str(home)
    assert check_root(h, home=h).status == "reject"                                  # 홈 자체
    assert check_root(str(home / "Library" / "Photos"), home=h).status == "reject"   # ~/Library
    assert check_root(str(icloud), home=h).status == "reject"                        # iCloud
    assert check_root(str(lib), home=h).status == "reject"                           # .photoslibrary
    assert check_root(str(tmp_path / "nope"), home=h).status == "reject"
    # 홈 아래 다른 폴더는 거부 아님(단 /Volumes 밖이라 확인)
    assert check_root(str(home / "Documents"), home=h).status == "confirm"


def test_library_elsewhere_is_allowed(tmp_path):
    other = tmp_path / "vol" / "Library" / "사진"
    other.mkdir(parents=True)
    st = check_root(str(other), home=str(tmp_path / "home"))
    assert st.status != "reject"


def test_volumes_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "VOLUMES_PREFIX", str(tmp_path.resolve()))
    d = tmp_path / "WD 150603" / "사진"
    d.mkdir(parents=True)
    assert check_root(str(d), home="/nonexistent-home").status == "ok"


# ------------------------------------------------------------------ 쓰기 · 공간 · 파일시스템

def test_write_rename_leaves_nothing(root):
    ok, msg = write_rename_test(str(root))
    assert ok, msg
    assert os.listdir(root) == []


def test_write_fails_on_readonly(root):
    os.chmod(root, 0o555)
    try:
        ok, msg = write_rename_test(str(root))
    finally:
        os.chmod(root, 0o755)
    assert not ok and msg


def test_preflight_ok_after_confirm(root):
    r = run_preflight(str(root))
    assert not r.ok and r.needs_confirm                                  # /Volumes 밖 -> 확인 필요
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert r.ok, r.errors
    assert r.writable and r.free_bytes > 0 and r.fs


def test_ntfs_aborts_exfat_warns(root, monkeypatch):
    monkeypatch.setattr(preflight, "fs_type", lambda p: "ntfs")
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert not r.ok and any("ntfs" in e for e in r.errors)
    monkeypatch.setattr(preflight, "fs_type", lambda p: "exfat")
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert r.ok and any("exfat" in w for w in r.warnings)
    monkeypatch.setattr(preflight, "fs_type", lambda p: "msdos")
    assert any("msdos" in w for w in run_preflight(str(root), confirm_outside_volumes=True).warnings)


def test_free_space(root, monkeypatch):
    import shutil
    from collections import namedtuple
    U = namedtuple("U", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: U(10, 10, 30 * 1024 ** 2))
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert not r.ok                                                     # 50MB 미만만 막음(F6)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: U(10, 10, 143 * 1024 ** 2))
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert r.ok and any("썸네일" in w for w in r.warnings)               # 그 위는 경고 + 썸네일 예상 용량
    monkeypatch.setattr(shutil, "disk_usage", lambda p: U(10, 10, 2 * 1024 ** 3))
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert r.ok and any("여유" in w for w in r.warnings)


def test_rejected_root_short_circuits(tmp_path):
    d = tmp_path / "Mobile Documents" / "x"
    d.mkdir(parents=True)
    r = run_preflight(str(d), confirm_outside_volumes=True)
    assert not r.ok and r.errors and not r.writable


# ------------------------------------------------------------------ 중첩 루트

def test_nested_roots(tmp_path):
    top = tmp_path / "사진"
    (top / "_organizer").mkdir(parents=True)
    child = top / "2025"
    (child / "_organizer").mkdir(parents=True)
    r = find_nested_roots(str(child))
    assert r["ancestors"] == [str(top.resolve())]
    r = find_nested_roots(str(top))
    assert r["descendants"] == ["2025"]
    res = run_preflight(str(child), confirm_outside_volumes=True)
    assert not any("상위" in w for w in res.warnings)                   # DB 없는 _organizer(열어보기만 함)는 무시(F6)
    (top / "_organizer" / "tidy.sqlite3").write_bytes(b"")
    res = run_preflight(str(child), confirm_outside_volumes=True)
    assert any("상위" in w for w in res.warnings)


# ------------------------------------------------------------------ LOCK

def test_lock_acquire_release(root):
    assert acquire_lock(str(root)).status == "acquired"
    info = read_lock(str(root))
    assert info["pid"] == os.getpid() and info["host"] == socket.gethostname() and info["time"]
    assert acquire_lock(str(root)).status == "acquired"                 # 같은 프로세스 재진입
    assert release_lock(str(root))
    assert read_lock(str(root)) is None


def test_lock_dead_pid_taken_over(root):
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    lp = preflight.lock_path(str(root))
    lp.parent.mkdir(parents=True)
    lp.write_text(json.dumps({"pid": p.pid, "host": socket.gethostname(), "time": 1}))
    res = acquire_lock(str(root))
    assert res.status == "taken_over"
    assert read_lock(str(root))["pid"] == os.getpid()


def test_lock_live_other_pid_busy(root):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lp = preflight.lock_path(str(root))
        lp.parent.mkdir(parents=True)
        lp.write_text(json.dumps({"pid": p.pid, "host": socket.gethostname(), "time": 1}))
        assert acquire_lock(str(root)).status == "busy"
        r = run_preflight(str(root), confirm_outside_volumes=True)
        assert not r.ok and any("실행 중" in e for e in r.errors)
        assert not release_lock(str(root))                               # 남의 LOCK 은 안 지움
        assert read_lock(str(root))["pid"] == p.pid
    finally:
        p.kill()
        p.wait()


def test_lock_other_host(root):
    lp = preflight.lock_path(str(root))
    lp.parent.mkdir(parents=True)
    lp.write_text(json.dumps({"pid": 1, "host": "other-mac.local", "time": 123}))
    res = acquire_lock(str(root))
    assert res.status == "other_host" and res.info["host"] == "other-mac.local"
    r = run_preflight(str(root), confirm_outside_volumes=True)
    assert not r.ok and r.needs_confirm and any("다른 맥" in m for m in r.needs_confirm)
    assert acquire_lock(str(root), force=True).status == "taken_over"
    assert read_lock(str(root))["host"] == socket.gethostname()


def test_lock_corrupt_file_taken_over(root):
    lp = preflight.lock_path(str(root))
    lp.parent.mkdir(parents=True)
    lp.write_text("not json")
    assert acquire_lock(str(root)).status == "taken_over"
