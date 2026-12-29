"""F10: G3 데이터 안전 리뷰 후속 — 각 지적의 재현 테스트 (합성 이미지만)."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest import mock

import pytest

from phototidy import candidates, config, faces, moves, xmp
from phototidy.scan import nfc, scan_into_db, scan_tree
from phototidy.server import App, detail_text
from tests.conftest import XMP_OSXPHOTOS, touch
from tests.t2util import base_image, item_id, pipeline, reasons_of, save

XMP_NO_RATING = XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", "")
XMP_KEYWORDS_ONLY = (XMP_NO_RATING
                     .replace('<Iptc4xmpExt:PersonInImage><rdf:Bag><rdf:li>홍길동</rdf:li></rdf:Bag></Iptc4xmpExt:PersonInImage>', "")
                     .replace("mwg-rs:Regions", "mwg-rs:Regionz"))


def reps(res):
    return {nfc(g.rep.rel): g for g in res.groups}


def roles(g):
    return sorted((r, nfc(e.name)) for e, r in g.companions)


# ================================================================ 1. 편집본 인식 (실제 이름 형태)

def test_osxphotos_edited_suffix_bundles_with_live_and_xmp(osx_tree):
    root, r = osx_tree
    res = scan_tree(str(root), ["osx"])
    got = reps(res)
    g = got[r["osx_orig"]]
    a = "20250503_142209_IMG_1234"
    assert roles(g) == sorted([("xmp", f"{a}.HEIC.xmp"), ("live", f"{a}.mov"), ("edit", f"{a}_edited.jpeg"),
                               ("xmp", f"{a}_edited.jpeg.xmp"), ("live", f"{a}_edited.mov")])
    assert r["osx_edited"] not in got                                  # 편집본은 단독 항목 아님
    assert not res.orphans or all("IMG_1234" not in o for o in res.orphans)


def test_prefixed_photos_app_edit(osx_tree):
    root, r = osx_tree
    got = reps(scan_tree(str(root), ["osx"]))
    assert roles(got[r["pre_orig"]]) == [("edit", "20250503_142210_IMG_E5678.JPG")]
    assert r["pre_edit"] not in got


def test_hfs_dup_suffix_stays_separate(osx_tree):
    root, r = osx_tree
    got = reps(scan_tree(str(root), ["osx"]))
    assert r["hfs_a"] in got and r["hfs_b"] in got
    assert roles(got[r["hfs_a"]]) == [] and roles(got[r["hfs_b"]]) == []   # ` (1)` 는 라이브 짝 안 지음


def test_tidy_suffix_keeps_edit_pair(osx_tree):
    root, r = osx_tree
    got = reps(scan_tree(str(root), ["osx"]))
    assert roles(got[r["tidy_orig"]]) == [("edit", "IMG_E1 (tidy-2).HEIC")]
    assert r["tidy_edit"] not in got
    assert roles(got[r["tidy_only_orig"]]) == [("edit", "IMG_E0009 (tidy-3).JPG")]   # 편집본에만 접미사
    assert r["tidy_only_edit"] not in got


def test_existing_img_e_form_still_works(tree):
    root, r = tree
    g = reps(scan_tree(str(root), ["2025"]))[r["jpg2"]]
    assert ("edit", "IMG_E0002.JPG") in roles(g)


def test_edit_without_original_is_standalone(root):
    save(base_image(1), root / "x" / "20250503_142209_IMG_4321_edited.jpeg")
    save(base_image(2), root / "x" / "IMG_E77.JPG")
    got = reps(scan_tree(str(root), ["x"]))
    assert set(got) == {"x/20250503_142209_IMG_4321_edited.jpeg", "x/IMG_E77.JPG"}


# ================================================================ 2. 완전중복 대표·일괄

def put_same(root, rels, seed=1):
    first = root / rels[0]
    save(base_image(seed), first)
    for rel in rels[1:]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(first.read_bytes())


def dup_rep(db):
    g = db.conn().execute("SELECT best FROM groups WHERE kind='dup'").fetchone()
    return db.conn().execute("SELECT rel FROM items WHERE id=?", (g["best"],)).fetchone()["rel"]


def test_rep_prefers_raw_companion_over_clean_folder(db, root):
    # 예전: 정리된 폴더가 동반 수보다 앞 → RAW 딸린 misc 사본이 후보가 됐다
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    touch(root / "2025/misc/a.dng", b"raw")
    pipeline(db, root, ["2025"])
    assert dup_rep(db) == "2025/misc/a.jpg"


def test_rep_rank_order_key():
    base = dict(rating=0, has_info=False, live=False, folder="2025/misc", ncomp=0, mtime=1, rel_nfc="z")
    clean = dict(base, folder="2025/20250301_x", rel_nfc="a")
    rich = dict(base, nrich=1, ncomp=1, rel_nfc="b")
    info = dict(base, has_info=True, rel_nfc="c")
    rated = dict(base, rating=3, rel_nfc="d")
    got = sorted([clean, rich, info, rated], key=candidates.rep_rank_key)
    assert [m["rel_nfc"] for m in got] == ["d", "c", "b", "a"]


def test_info_only_here_includes_raw_edit_keywords(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg", "2025/misc2/a.jpg"])
    (root / "2025/20250301_trip/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")      # 대표: 인물+키워드
    (root / "2025/misc/a.jpg.xmp").write_text(XMP_KEYWORDS_ONLY, "utf-8")            # 키워드만 — 대표에도 있음
    pipeline(db, root, ["2025"])
    assert dup_rep(db) == "2025/20250301_trip/a.jpg"
    d = json.loads(reasons_of(db, "2025/misc/a.jpg")["dup"]["detail"])
    assert not d.get("info_only_here")
    # 키워드가 이 사본에만 — 대표는 별점(★3)으로 정해지고 키워드 사본이 후보
    put_same(root, ["2026/20260101_x/b.jpg", "2026/misc/b.jpg"], seed=2)
    (root / "2026/misc/b.jpg.xmp").write_text(XMP_KEYWORDS_ONLY, "utf-8")
    pipeline(db, root, ["2026"])
    with db.transaction() as c:
        c.execute("UPDATE items SET rating=3 WHERE rel='2026/20260101_x/b.jpg'")
    candidates.rebuild_groups_and_reasons(db, ["2026"], root)
    d = json.loads(reasons_of(db, "2026/misc/b.jpg")["dup"]["detail"])
    assert d.get("info_only_here") == 1 and d["only"] == ["keywords"]
    assert "키워드" in detail_text("dup", d)


def test_info_only_here_edit_companion(db, root):
    # 두 사본 모두 RAW 동반(대표 동률) + 한쪽에만 편집본 → 편집본 쪽이 대표, 남은 쪽엔 표시 없음
    put_same(root, ["2025/20250301_trip/IMG_1.JPG", "2025/misc/IMG_1.JPG"])
    save(base_image(7), root / "2025/misc/IMG_E1.JPG")
    pipeline(db, root, ["2025"])
    assert dup_rep(db) == "2025/misc/IMG_1.JPG"
    # 대표 순위를 강제로 뒤집어(★) 편집본 쪽이 후보가 되면 info_only_here + only=edit
    with db.transaction() as c:
        c.execute("UPDATE items SET rating=3 WHERE rel='2025/20250301_trip/IMG_1.JPG'")
    candidates.rebuild_groups_and_reasons(db, ["2025"], root)
    rr = reasons_of(db, "2025/misc/IMG_1.JPG")["dup"]
    d = json.loads(rr["detail"])
    assert d.get("info_only_here") == 1 and d["only"] == ["edit"]
    assert "편집본" in detail_text("dup", d)
    assert not candidates.is_sure(db, rr["item_id"], "dup", rr["score"], d)


@pytest.fixture
def app(tmp_path, root):
    home = tmp_path / "home"
    home.mkdir()
    a = App(home=str(home))
    yield a
    a.shutdown()


def test_bulk_blocked_for_raw_or_edit_copy(app, root):
    # 대표·후보 둘 다 RAW 동반이면 info_only_here 는 없다 — 그래도 일괄·제안대로에선 빠져야 한다
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    touch(root / "2025/20250301_trip/a.dng", b"raw1")
    touch(root / "2025/misc/a.dng", b"raw2")
    assert app.set_root(str(root), confirm=True)
    db = app.ensure_db()
    app.set_scope(["2025"])
    pipeline(db, app.root, ["2025"])
    cand = item_id(db, "2025/misc/a.jpg")
    det = json.loads(reasons_of(db, "2025/misc/a.jpg")["dup"]["detail"])
    assert not det.get("info_only_here")
    gid = db.conn().execute("SELECT id FROM groups WHERE kind='dup'").fetchone()["id"]
    r = app.decide_group(gid)
    assert r["ids"] == [] and r["skipped"] == [cand]
    r = app.decide([cand], "drop", bulk=True)
    assert r["ids"] == [] and r["skipped"] == [cand]
    assert app._no_bulk(cand, det)
    assert app.decide([cand], "drop")["ids"] == [cand]                 # 하나씩은 된다


def test_basket_raw_count_and_only_here(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    touch(root / "2025/misc/a.dng", b"raw")
    pipeline(db, root)
    cand = item_id(db, "2025/20250301_trip/a.jpg")                     # RAW 없는 쪽이 후보
    st = os.stat(root / "2025/20250301_trip/a.jpg")
    db.set_decision(cand, "drop", st.st_size, st.st_mtime_ns)
    b = moves.basket_summary(db, root)
    assert b["raw_count"] == 0 and b["info_only_here_count"] == 0
    # 반대로 RAW 딸린 쪽을 버리면 RAW 동반 수 + "이 사본에만"
    db.set_decision(cand, "undecided")
    rawc = item_id(db, "2025/misc/a.jpg")
    st = os.stat(root / "2025/misc/a.jpg")
    db.set_decision(rawc, "drop", st.st_size, st.st_mtime_ns)
    b = moves.basket_summary(db, root)
    assert b["raw_count"] == 1 and b["info_only_here_count"] == 1


def test_confirm_dialog_has_raw_row():
    js = (Path(__file__).resolve().parent.parent / "phototidy" / "web" / "app.js").read_text("utf-8")
    assert "b.raw_count" in js


# ================================================================ 3. xmp 되돌리기 — 사이드카 없음은 실패

def test_xmp_undo_missing_sidecar_is_partial(db, root):
    with db.transaction() as c:
        c.execute("INSERT INTO xmp_batches(batch, at, state) VALUES('xb', 0, 'done')")
        c.execute("INSERT INTO xmp_writes(batch, item_id, path, added, created) VALUES(?,?,?,?,1)",
                  ("xb", 1, str(root / "gone.jpg.xmp"),
                   json.dumps({"path": str(root / "gone.jpg.xmp"), "created": True,
                               "added_values": [{"kind": "person", "name": "홍길동"}]})))
    faces.ensure_tables(db)
    with db.transaction() as c:
        c.execute("INSERT INTO face_meta(face_id, written_batch) VALUES(1, 'xb')")
    u = faces.xmp_undo_batch(db, root, "xb")
    assert u["undone"] == 0 and len(u["failed"]) == 1 and u["failed"][0]["missing"]
    assert db.conn().execute("SELECT state FROM xmp_batches WHERE batch='xb'").fetchone()[0] == "undo-partial"
    assert db.conn().execute("SELECT written_batch FROM face_meta WHERE face_id=1").fetchone()[0] == "xb"


# ================================================================ 4·5. xmp 쓰기 fsync · 백업 경로

def _plan(photo: Path):
    return xmp.plan_write(photo, ["새사람"], [xmp.Region(name="새사람", x=0.1, y=0.1, w=0.1, h=0.1, type="Face")],
                          1, dims=(64, 64))


def test_xmp_write_uses_fullfsync(root):
    save(base_image(1), root / "2025/a.jpg")
    (root / "2025/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")
    with mock.patch.object(xmp, "fullfsync", wraps=xmp.fullfsync) as ff, \
            mock.patch.object(xmp.os, "fsync", side_effect=AssertionError("plain fsync")):
        wr = xmp.apply_write(_plan(root / "2025/a.jpg"), root / "_organizer/xmp-backup/b1", root=root)
    assert wr.ok, wr.error
    assert ff.call_count >= 2                                          # tmp 파일 + 백업 복사


def test_backup_path_is_batch_rel_and_collision_suffix(root):
    save(base_image(1), root / "2025/trip/a.jpg")
    (root / "2025/trip/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")
    bdir = root / "_organizer/xmp-backup/b1"
    wr = xmp.apply_write(_plan(root / "2025/trip/a.jpg"), bdir, root=root)
    assert wr.ok and wr.backup_path == bdir / "2025/trip/a.jpg.xmp"
    assert wr.backup_path.read_text("utf-8") == XMP_NO_RATING          # 쓰기 전 원본
    wr2 = xmp.apply_write(xmp.plan_write(root / "2025/trip/a.jpg", ["또사람"], [], 1, dims=(64, 64)), bdir, root=root)
    assert wr2.ok and wr2.backup_path == bdir / "2025/trip/a.jpg-2.xmp"
    # 되돌리기는 backup_path 와 무관하게 추가값만 뺀다 — 새 구조에서도 왕복
    assert xmp.undo_write(wr2.to_dict(), bdir / "undone").ok
    assert xmp.undo_write(wr.to_dict(), bdir / "undone").ok
    info = xmp.read_xmp(root / "2025/trip/a.jpg.xmp")
    assert "새사람" not in info.persons and "또사람" not in info.persons and "홍길동" in info.persons


def test_backup_without_root_keeps_flat_layout(root):
    save(base_image(1), root / "a.jpg")
    (root / "a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")
    wr = xmp.apply_write(_plan(root / "a.jpg"), root / "bk")
    assert wr.ok and wr.backup_path == root / "bk" / "a.jpg.xmp"
