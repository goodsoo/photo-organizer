"""F11: G2 F10 후속 — xmp 되돌리기 재시도 멱등, 동반 흡수 시 결정 보호, (tidy-N) 편집본 짝 제한 (합성 이미지만)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from phototidy import faces, xmp
from phototidy.scan import nfc, scan_into_db, scan_tree
from tests.conftest import XMP_OSXPHOTOS
from tests.t2util import base_image, item_id, save

XMP_NO_RATING = XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", "")


# ================================================================ 1. xmp 되돌리기 재시도 멱등

def _write(photo: Path, root: Path, batch: str):
    plan = xmp.plan_write(photo, ["새사람"], [xmp.Region(name="새사람", x=0.1, y=0.1, w=0.1, h=0.1, type="Face")],
                          1, dims=(64, 64))
    wr = xmp.apply_write(plan, faces.backup_dir(root, batch), root=root)
    assert wr.ok, wr.error
    return wr


def _batch(db, root, recs):
    faces.ensure_tables(db)
    with db.transaction() as c:
        c.execute("INSERT INTO xmp_batches(batch, at, state) VALUES('xb', 0, 'done')")
        for i, rec in enumerate(recs, 1):
            c.execute("INSERT INTO xmp_writes(batch, item_id, path, added, created) VALUES(?,?,?,?,?)",
                      ("xb", i, rec["path"], json.dumps(rec, ensure_ascii=False), 1 if rec.get("created") else 0))


def _setup(db, root):
    save(base_image(1), root / "2025/a.jpg")
    (root / "2025/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")       # 기존 사이드카에 값 추가
    save(base_image(2), root / "2025/b.jpg")                            # 새 사이드카 생성
    wa, wb = _write(root / "2025/a.jpg", root, "xb"), _write(root / "2025/b.jpg", root, "xb")
    assert wb.created
    gone = {"path": str(root / "2025/gone.jpg.xmp"), "created": True,
            "added_values": [{"kind": "person", "name": "홍길동"}]}
    _batch(db, root, [wa.to_dict(), wb.to_dict(), gone])
    return wa, wb


def test_undo_retry_skips_done_rows_only_missing_fails(db, root):
    wa, wb = _setup(db, root)
    u1 = faces.xmp_undo_batch(db, root, "xb")
    assert u1["undone"] == 2 and len(u1["failed"]) == 1 and u1["failed"][0]["missing"]
    assert not wb.path.exists()                                         # undone/ 으로 이동
    u2 = faces.xmp_undo_batch(db, root, "xb")                           # 두 번째 누름
    assert u2["undone"] == 0 and u2["already"] == 2
    assert [f["path"] for f in u2["failed"]] == [str(root / "2025/gone.jpg.xmp")]
    assert db.conn().execute("SELECT state FROM xmp_batches WHERE batch='xb'").fetchone()[0] == "undo-partial"
    assert "새사람" not in xmp.read_xmp(wa.path).persons and "홍길동" in xmp.read_xmp(wa.path).persons


def test_undo_retry_legacy_row_already_in_undone_dir_is_success(db, root):
    wa, wb = _setup(db, root)
    # 표시 기능 전 시도: b 의 새 사이드카는 이미 undone/ 으로 옮겨졌지만 행엔 표시가 없다
    assert xmp.undo_write(wb.to_dict(), faces.backup_dir(root, "xb") / "undone", root=root).action == "moved_to_trash"
    u = faces.xmp_undo_batch(db, root, "xb")
    assert u["undone"] == 2
    assert [f["path"] for f in u["failed"]] == [str(root / "2025/gone.jpg.xmp")]


# ================================================================ 2. 동반으로 흡수된 옛 항목에 결정이 있으면

def test_absorbed_decided_item_resets_rep_drop(db, root):
    save(base_image(3), root / "2025/IMG_0007.JPG")
    save(base_image(4), root / "2025/IMG_E0007.JPG")
    scan_into_db(db, str(root), ["2025"])
    orig = item_id(db, "2025/IMG_0007.JPG")
    # 이전 버전에서는 편집본이 독립 항목이었다(직접 행을 만들어 재현) — 편집본은 '남김'
    st = os.stat(root / "2025/IMG_E0007.JPG")
    now = int(time.time())
    with db.transaction() as c:
        cur = c.execute("INSERT INTO items(rel, rel_nfc, folder, size, mtime, qhash, ext, kind, first_seen, last_seen) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("2025/IMG_E0007.JPG", nfc("2025/IMG_E0007.JPG"), "2025", st.st_size, st.st_mtime_ns,
                         "q", ".jpg", "photo", now, now))
        edit_id = cur.lastrowid
    db.set_decision(edit_id, "keep")
    so = os.stat(root / "2025/IMG_0007.JPG")
    db.set_decision(orig, "drop", so.st_size, so.st_mtime_ns)
    s = scan_into_db(db, str(root), ["2025"])
    assert db.get_decision(orig) == "undecided"
    assert any("IMG_E0007.JPG" in w and "미결정" in w for w in s.warnings)


def test_absorbed_undecided_item_keeps_rep_drop(db, root):
    save(base_image(3), root / "2025/IMG_0007.JPG")
    save(base_image(4), root / "2025/IMG_E0007.JPG")
    scan_into_db(db, str(root), ["2025"])
    orig = item_id(db, "2025/IMG_0007.JPG")
    db.set_decision(orig, "drop")
    s = scan_into_db(db, str(root), ["2025"])                           # 흡수된 옛 항목 없음 — 그대로
    assert db.get_decision(orig) == "drop"
    assert not any("미결정" in w for w in s.warnings)


# ================================================================ 3. 편집본에만 (tidy-N) + 원본에 이미 편집본

def test_tidy_suffix_only_edit_not_paired_when_orig_has_edit(root):
    save(base_image(5), root / "2025/IMG_0009.JPG")
    save(base_image(6), root / "2025/IMG_E0009.JPG")
    save(base_image(7), root / "2025/IMG_E0009 (tidy-3).JPG")
    got = {nfc(g.rep.rel): g for g in scan_tree(str(root), ["2025"]).groups}
    g = got["2025/IMG_0009.JPG"]
    assert sorted((r, nfc(e.name)) for e, r in g.companions) == [("edit", "IMG_E0009.JPG")]
    assert "2025/IMG_E0009 (tidy-3).JPG" in got                         # 독립 항목
    assert "2025/IMG_E0009.JPG" not in got
