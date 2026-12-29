import sqlite3
import threading

import pytest

from phototidy import config
from phototidy.db import SchemaError, TidyDB, db_path, fullfsync, open_db, rotate_backup


def test_schema_and_pragmas(root):
    db = open_db(root, backup=False)
    c = db.conn()
    assert db.schema_version() == config.SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert c.execute("PRAGMA synchronous").fetchone()[0] == 2          # FULL
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("items", "companions", "steps", "quality", "groups", "group_members", "reasons", "decisions",
              "faces", "persons", "face_rejects", "moves", "xmp_batches", "xmp_writes", "judgments"):
        assert t in tables
    cols = {r["name"] for r in c.execute("PRAGMA table_info(decisions)")}
    assert {"size", "mtime"} <= cols                                   # §13
    db.close()
    assert db_path(root).exists()


def test_reopen_keeps_schema(root):
    db = open_db(root, backup=False)
    db.set_meta("k", "v")
    db.close()
    db2 = open_db(root, backup=False)
    assert db2.get_meta("k") == "v"
    db2.close()


def test_newer_schema_refused(root):
    db = open_db(root, backup=False)
    db.conn().execute("PRAGMA user_version=99")
    db.close()
    with pytest.raises(SchemaError):
        open_db(root, backup=False)


def test_thread_local_connections(db):
    main = db.conn()
    assert db.conn() is main
    other = []
    t = threading.Thread(target=lambda: other.append(db.conn()))
    t.start()
    t.join()
    assert other[0] is not main
    # 다른 스레드에서도 같은 데이터가 보임
    db.set_meta("a", "1")
    seen = []
    t = threading.Thread(target=lambda: seen.append(db.get_meta("a")))
    t.start()
    t.join()
    assert seen == ["1"]


def test_transaction_rollback(db):
    with pytest.raises(RuntimeError):
        with db.transaction() as c:
            c.execute("INSERT INTO meta VALUES('x','1')")
            raise RuntimeError
    assert db.get_meta("x") is None


def test_batch_commits_every_n(db):
    other = sqlite3.connect(str(db.path), timeout=5)
    try:
        with db.batch(every=3) as b:
            c = db.conn()
            for i in range(7):
                c.execute("INSERT INTO meta VALUES(?,?)", (f"k{i}", "v"))
                b.tick()
                visible = other.execute("SELECT COUNT(*) FROM meta").fetchone()[0]
                # 3개마다 커밋 -> 다른 연결에서 3, 6 개가 보임
                assert visible == (i + 1) // 3 * 3
        assert other.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 7
    finally:
        other.close()


def test_default_batch_size_is_200():
    assert config.COMMIT_EVERY == 200


def test_decisions_three_states(db):
    with db.transaction() as c:
        c.execute("INSERT INTO items(rel,rel_nfc,folder,size,mtime,ext,kind,first_seen,last_seen) "
                  "VALUES('a.jpg','a.jpg','',1,1,'.jpg','photo',0,0)")
    assert db.get_decision(1) == "undecided"
    db.set_decision(1, "drop", size=10, mtime=20)
    assert db.get_decision(1) == "drop"
    r = db.conn().execute("SELECT size,mtime FROM decisions WHERE item_id=1").fetchone()
    assert (r["size"], r["mtime"]) == (10, 20)
    db.set_decision(1, "keep")
    assert db.get_decision(1) == "keep"
    with pytest.raises(sqlite3.IntegrityError):
        db.set_decision(1, "bogus")


def test_backup_rotation(root):
    p = db_path(root)
    db = open_db(root)                       # 처음: DB 없음 -> 백업 없음
    assert db.backup_status == "skipped:no-db"
    db.set_meta("gen", "1")
    db.close()
    db = open_db(root)                       # .bak1 생김
    assert db.backup_status == "ok"
    bak1 = p.with_name(p.name + ".bak1")
    bak2 = p.with_name(p.name + ".bak2")
    assert bak1.exists() and not bak2.exists()
    db.set_meta("gen", "2")
    db.close()
    db = open_db(root)                       # .bak1 -> .bak2
    assert bak2.exists()
    c = sqlite3.connect(str(bak2))
    assert c.execute("SELECT value FROM meta WHERE key='gen'").fetchone()[0] == "1"
    c.close()
    c = sqlite3.connect(str(bak1))
    assert c.execute("SELECT value FROM meta WHERE key='gen'").fetchone()[0] == "2"
    c.close()
    db.close()


def test_backup_skipped_when_corrupt(root):
    db = open_db(root, backup=False)
    db.set_meta("g", "1")
    db.close()
    p = db_path(root)
    good = p.read_bytes()
    p.write_bytes(good[:4096] + b"\x00" * 4096 + good[8192:] if len(good) > 8192 else b"garbage" * 1000)
    assert rotate_backup(p).startswith("skipped")
    assert not p.with_name(p.name + ".bak1").exists()


def test_fullfsync(tmp_path):
    f = tmp_path / "x.bin"
    f.write_bytes(b"1")
    fullfsync(f)                             # 경로
    fd = __import__("os").open(str(f), __import__("os").O_RDONLY)
    try:
        fullfsync(fd)                        # fd
    finally:
        __import__("os").close(fd)


def test_db_fullfsync_method(db):
    db.set_meta("a", "b")
    db.fullfsync()
