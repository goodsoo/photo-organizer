"""SQLite 저장소 `<루트>/_organizer/tidy.sqlite3` (plan §5.2 + §13).

- 스레드별 연결(`threading.local`), busy_timeout 5000, journal_mode=DELETE, synchronous=FULL
- 시작 백업: quick_check 통과 때만 `.bak1` -> `.bak2` 순환 후 복사
- `fullfsync()` : macOS F_FULLFSYNC (이동·xmp 쓰기 전후 호출)
- `db.batch()` : N장(기본 200)마다 커밋하는 헬퍼
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterator

from . import config

# 휴지 쪽에 있어 화면·후보·바구니·xmp 에서 숨길 항목(F15).
# done 행이 있으면 숨기되, 같은 묶음에 이미 되돌린(undone) 행이 있고 남은 done 행이 대표(src = 지금 items.rel)가
# 아니면 숨기지 않는다 — 대표는 원위치로 돌아왔는데 동반(MOV·xmp)만 휴지에 남은 경우(항목이 영구히 숨지 않게).
_MOVED_DONE_COND = ("mv.state='done' AND (mv.src=mi.rel OR NOT EXISTS (SELECT 1 FROM moves u "
                    "WHERE u.batch=mv.batch AND u.item_id=mv.item_id AND u.state='undone'))")
MOVED_IDS_SQL = ("SELECT DISTINCT mv.item_id FROM moves mv JOIN items mi ON mi.id=mv.item_id "
                 "WHERE mv.state='intent' OR (" + _MOVED_DONE_COND + ")")
MOVED_DONE_IDS_SQL = ("SELECT DISTINCT mv.item_id FROM moves mv JOIN items mi ON mi.id=mv.item_id "
                      "WHERE " + _MOVED_DONE_COND)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  rel TEXT NOT NULL,              -- 원래 표기(NFD 일 수 있음)
  rel_nfc TEXT NOT NULL UNIQUE,   -- NFC 키
  folder TEXT NOT NULL,           -- rel 의 상위 폴더(원래 표기, 루트 직속이면 '')
  size INTEGER NOT NULL,
  mtime INTEGER NOT NULL,         -- st_mtime_ns
  qhash TEXT,                     -- 앞뒤 64KB blake2b
  ext TEXT NOT NULL,              -- 소문자, 점 포함
  kind TEXT NOT NULL,             -- photo | video | raw
  taken_at TEXT, w INTEGER, h INTEGER, orientation INTEGER,
  rating INTEGER, burst_id TEXT, content_id TEXT,
  has_xmp INTEGER NOT NULL DEFAULT 0,
  xmp_ok INTEGER,                 -- NULL=미확인 1=파싱 성공 0=실패
  gone INTEGER NOT NULL DEFAULT 0,
  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS items_folder ON items(folder);
CREATE INDEX IF NOT EXISTS items_fp ON items(size, qhash);
CREATE INDEX IF NOT EXISTS items_gone ON items(gone);

CREATE TABLE IF NOT EXISTS companions (
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  rel TEXT NOT NULL,
  rel_nfc TEXT NOT NULL,
  role TEXT NOT NULL,             -- xmp | aae | live | edit | raw
  size INTEGER, mtime INTEGER,
  PRIMARY KEY (item_id, rel_nfc)
);

CREATE TABLE IF NOT EXISTS steps (
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  step TEXT NOT NULL, ver INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (item_id, step)
);

CREATE TABLE IF NOT EXISTS quality (
  item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
  blur REAL, bright REAL, dark_clip REAL, dhash TEXT, sha256 TEXT,
  face_q REAL, is_utility INTEGER, labels TEXT   -- labels = JSON
);

CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,             -- dup | similar | burst
  best INTEGER                    -- items.id
);
CREATE TABLE IF NOT EXISTS group_members (
  group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  PRIMARY KEY (group_id, item_id)
);

CREATE TABLE IF NOT EXISTS reasons (
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  reason TEXT NOT NULL, score REAL, detail TEXT,
  PRIMARY KEY (item_id, reason)
);

-- 결정 3상태: undecided 는 행 없음 또는 state='undecided'. size/mtime = 결정 시점 stat (§13, 이동 직전 대조)
CREATE TABLE IF NOT EXISTS decisions (
  item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
  state TEXT NOT NULL CHECK (state IN ('undecided','drop','keep')),
  at INTEGER NOT NULL,
  size INTEGER, mtime INTEGER
);

CREATE TABLE IF NOT EXISTS persons (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE       -- NFC
);
CREATE TABLE IF NOT EXISTS faces (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  box TEXT, det REAL, emb BLOB,
  person_id INTEGER REFERENCES persons(id),
  source TEXT NOT NULL,           -- xmp | auto | manual
  state TEXT NOT NULL,            -- suggested | confirmed | rejected | unknown
  cluster INTEGER
);
CREATE INDEX IF NOT EXISTS faces_item ON faces(item_id);
CREATE TABLE IF NOT EXISTS face_rejects (
  face_id INTEGER NOT NULL, person_id INTEGER NOT NULL,
  PRIMARY KEY (face_id, person_id)
);

CREATE TABLE IF NOT EXISTS moves (
  id INTEGER PRIMARY KEY,
  batch TEXT NOT NULL,
  item_id INTEGER NOT NULL,
  src TEXT NOT NULL, dst TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('intent','done','undone')),
  at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS moves_batch ON moves(batch);

CREATE TABLE IF NOT EXISTS xmp_batches (
  batch TEXT PRIMARY KEY, at INTEGER NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS xmp_writes (
  id INTEGER PRIMARY KEY,
  batch TEXT NOT NULL, item_id INTEGER, path TEXT NOT NULL,
  added TEXT,                     -- JSON: 이 묶음이 추가한 값
  created INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS judgments (
  item_id INTEGER NOT NULL, verdict TEXT NOT NULL, reason TEXT, note TEXT,
  batch TEXT, at INTEGER NOT NULL
);
"""


class SchemaError(RuntimeError):
    pass


def db_path(root: str | os.PathLike) -> Path:
    return Path(root) / config.ORGANIZER_DIRNAME / config.DB_FILENAME


def fullfsync(target) -> None:
    """파일 경로 또는 fd 를 디스크까지 강제 플러시(macOS F_FULLFSYNC, 안 되면 fsync)."""
    own = False
    fd = target
    if not isinstance(target, int):
        fd = os.open(str(target), os.O_RDONLY)
        own = True
    try:
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except (OSError, AttributeError):
            os.fsync(fd)
    finally:
        if own:
            os.close(fd)


def fullfsync_dir(path) -> None:
    """디렉터리 엔트리(rename 결과)를 플러시."""
    try:
        fullfsync(path)
    except OSError:
        pass


def _quick_check(path: Path) -> bool:
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = c.execute("PRAGMA quick_check").fetchone()
            return bool(row) and row[0] == "ok"
        finally:
            c.close()
    except sqlite3.Error:
        return False


def rotate_backup(path: Path) -> str:
    """quick_check 통과 시에만 .bak1 -> .bak2 순환 후 .bak1 로 복사. 반환: 'ok' | 'skipped:<이유>'."""
    if not path.exists():
        return "skipped:no-db"
    if not _quick_check(path):
        return "skipped:quick_check-failed"
    bak1 = path.with_name(path.name + ".bak1")
    bak2 = path.with_name(path.name + ".bak2")
    if bak1.exists():
        os.replace(bak1, bak2)
    tmp = path.with_name(path.name + ".bak.tmp")
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    fullfsync(tmp)
    os.replace(tmp, bak1)
    return "ok"


class Batch:
    """한 트랜잭션을 열어 두고 tick() 이 `every` 번 불릴 때마다 커밋."""

    def __init__(self, db: "TidyDB", every: int):
        self.db, self.every, self.n = db, every, 0

    def tick(self, count: int = 1) -> bool:
        self.n += count
        if self.n >= self.every:
            self.db._commit_and_reopen()
            self.n = 0
            return True
        return False


class TidyDB:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._all_lock = threading.Lock()
        self.warnings: list[str] = []
        self.backup_status = "not-run"

    # ------------------------------------------------------------ 연결
    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.path), timeout=config.DB_BUSY_TIMEOUT_MS / 1000,
                            isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute(f"PRAGMA busy_timeout={config.DB_BUSY_TIMEOUT_MS}")
        c.execute("PRAGMA journal_mode=DELETE")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA foreign_keys=ON")
        with self._all_lock:
            self._all.append(c)
        return c

    def conn(self) -> sqlite3.Connection:
        """현재 스레드의 연결 (없으면 만든다)."""
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = self._connect()
        return c

    def close(self) -> None:
        with self._all_lock:
            conns, self._all = self._all, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass
        self._local = threading.local()

    # ------------------------------------------------------------ 스키마
    def init_schema(self) -> None:
        c = self.conn()
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        if ver > config.SCHEMA_VERSION:
            raise SchemaError(f"DB 스키마 {ver} 가 이 코드({config.SCHEMA_VERSION})보다 새 버전입니다")
        if ver == 0:
            c.executescript(SCHEMA)
            c.execute(f"PRAGMA user_version={config.SCHEMA_VERSION}")
        # ver < SCHEMA_VERSION 마이그레이션은 버전 2 가 생길 때 여기에

    def schema_version(self) -> int:
        return self.conn().execute("PRAGMA user_version").fetchone()[0]

    # ------------------------------------------------------------ 트랜잭션
    def _in_tx(self) -> bool:
        return self.conn().in_transaction

    def _commit_and_reopen(self) -> None:
        c = self.conn()
        c.execute("COMMIT")
        c.execute("BEGIN IMMEDIATE")

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT (예외면 ROLLBACK). 중첩 호출은 바깥 트랜잭션에 합류."""
        c = self.conn()
        if c.in_transaction:
            yield c
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        else:
            if c.in_transaction:
                c.execute("COMMIT")

    @contextlib.contextmanager
    def batch(self, every: int = config.COMMIT_EVERY) -> Iterator[Batch]:
        """`with db.batch() as b: ... b.tick()` — tick 이 every 번 쌓이면 커밋 후 새 트랜잭션."""
        with self.transaction():
            yield Batch(self, every)

    def fullfsync(self) -> None:
        """DB 파일과 폴더를 F_FULLFSYNC (커밋 뒤 호출)."""
        if self.path.exists():
            fullfsync(self.path)
        fullfsync_dir(self.path.parent)

    # ------------------------------------------------------------ meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        r = self.conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as c:
            c.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ------------------------------------------------------------ 결정 (3상태)
    def set_decision(self, item_id: int, state: str, size: int | None = None,
                     mtime: int | None = None) -> None:
        """state: undecided|drop|keep. size/mtime = 결정 시점 stat(이동 직전 대조용)."""
        with self.transaction() as c:
            c.execute(
                "INSERT INTO decisions(item_id,state,at,size,mtime) VALUES(?,?,?,?,?) "
                "ON CONFLICT(item_id) DO UPDATE SET state=excluded.state, at=excluded.at, "
                "size=excluded.size, mtime=excluded.mtime",
                (item_id, state, int(time.time()), size, mtime))

    def get_decision(self, item_id: int) -> str:
        r = self.conn().execute("SELECT state FROM decisions WHERE item_id=?", (item_id,)).fetchone()
        return r["state"] if r else "undecided"


def open_db(root: str | os.PathLike, backup: bool = True) -> TidyDB:
    """`<루트>/_organizer/tidy.sqlite3` 를 열고(없으면 만들고) 스키마 보장. 백업 순환은 시작 때 1회."""
    p = db_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = TidyDB(p)
    if backup:
        db.backup_status = rotate_backup(p)
        if db.backup_status.startswith("skipped:quick_check"):
            db.warnings.append("DB 검사(quick_check)에 실패해 백업을 순환하지 않았습니다, .bak1 을 확인하세요")
    db.init_schema()
    return db
