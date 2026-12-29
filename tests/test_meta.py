import os

import pytest

from phototidy import config, meta
from phototidy.scan import scan_into_db
from tests.conftest import XMP_OSXPHOTOS, make_image
from tests.t2util import base_image, item_id, save


def _ids(db):
    return [r["id"] for r in db.conn().execute("SELECT id FROM items WHERE gone=0")]


def test_parse_taken():
    assert meta.parse_taken("2025:03:01 10:20:30") == "2025-03-01T10:20:30"
    assert meta.parse_taken("2025:03:01 10:20:30", "+09:00") == "2025-03-01T10:20:30+09:00"
    assert meta.parse_taken("0000:00:00 00:00:00") is None
    assert meta.parse_taken(None) is None
    assert meta.taken_naive("2025-03-01T10:20:30+09:00").minute == 20


@pytest.mark.skipif(meta.find_exiftool() is None, reason="exiftool 없음")
def test_exiftool_batch_reads_taken_size_orientation(db, root):
    save(base_image(1, (200, 100)), root / "2025" / "a.jpg", taken="2025:03:01 10:20:30", orientation=6, make="TestCam")
    save(base_image(2), root / "2025" / "b.jpg")
    scan_into_db(db, str(root))
    res = meta.run_meta(db, root)
    assert res["exiftool"] and res["done"] == 2
    a = db.conn().execute("SELECT * FROM items WHERE rel='2025/a.jpg'").fetchone()
    assert a["taken_at"].startswith("2025-03-01T10:20:30")
    assert (a["w"], a["h"], a["orientation"]) == (200, 100, 6)
    m = db.conn().execute("SELECT make FROM item_meta WHERE item_id=?", (a["id"],)).fetchone()
    assert m["make"] == "TestCam"
    b = db.conn().execute("SELECT * FROM items WHERE rel='2025/b.jpg'").fetchone()
    assert b["taken_at"] is None


def test_pil_fallback_without_exiftool(db, root, monkeypatch):
    monkeypatch.setattr(meta, "find_exiftool", lambda: None)
    save(base_image(1, (200, 100)), root / "2025" / "a.jpg", taken="2025:03:01 10:20:30", orientation=3)
    scan_into_db(db, str(root))
    res = meta.run_meta(db, root)
    assert res["done"] == 1 and not res["exiftool"] and res["warnings"]
    a = db.conn().execute("SELECT * FROM items").fetchone()
    assert a["taken_at"].startswith("2025-03-01T10:20:30") and a["orientation"] == 3 and a["w"] == 200
    assert a["burst_id"] is None and a["content_id"] is None


def test_xmp_rating_and_ok_and_steps_skip(db, root, monkeypatch):
    monkeypatch.setattr(meta, "find_exiftool", lambda: None)
    y = root / "2025"
    make_image(y / "fav.jpg", 1)
    (y / "fav.jpg.xmp").write_text(XMP_OSXPHOTOS, "utf-8")          # Rating 5
    make_image(y / "bad.jpg", 2)
    (y / "bad.jpg.xmp").write_text("<<<not xml", "utf-8")
    make_image(y / "plain.jpg", 3)
    scan_into_db(db, str(root))
    meta.run_meta(db, root)
    g = lambda rel: db.conn().execute("SELECT rating, xmp_ok FROM items WHERE rel=?", (rel,)).fetchone()
    assert (g("2025/fav.jpg")["rating"], g("2025/fav.jpg")["xmp_ok"]) == (5, 1)
    assert g("2025/bad.jpg")["xmp_ok"] == 0
    assert g("2025/plain.jpg")["xmp_ok"] is None
    again = meta.run_meta(db, root)                                # steps 로 건너뜀
    assert again["done"] == 0


def test_missing_file_marks_gone(db, root, monkeypatch):
    monkeypatch.setattr(meta, "find_exiftool", lambda: None)
    make_image(root / "2025" / "a.jpg", 1)
    scan_into_db(db, str(root))
    os.remove(root / "2025" / "a.jpg")
    res = meta.run_meta(db, root)
    assert res["gone"] == 1
    assert db.conn().execute("SELECT gone FROM items").fetchone()["gone"] == 1


def test_content_id_map(db, root):
    make_image(root / "2025" / "a.jpg", 1)
    scan_into_db(db, str(root))
    iid = item_id(db, "2025/a.jpg")
    with db.transaction() as c:
        c.execute("UPDATE items SET content_id='CID-1' WHERE id=?", (iid,))
    assert meta.content_id_map(db) == {"2025/a.jpg": "CID-1"}
