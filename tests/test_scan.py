import os
import shutil
import unicodedata

from phototidy import config
from phototidy.scan import (Scope, build_groups, FileEntry, list_top_folders, nfc, qhash, scan_into_db,
                            scan_tree, split_ext)
from tests.conftest import make_image, touch


def reps(res):
    return {nfc(g.rep.rel): g for g in res.groups}


def roles(g):
    return sorted((r, nfc(e.name)) for e, r in g.companions)


# ------------------------------------------------------------------ 제외 규칙

def test_exclusion_rules_default_scope(tree):
    root, r = tree
    got = set(reps(scan_tree(str(root))))
    assert nfc(r["phone"]) in got                                    # 연도 안 _phone 은 포함
    assert nfc(r["sub_z"]) in got
    assert "top.jpg" in got                                          # 루트 직속 파일
    assert not any("_albums" in g for g in got)                      # 루트 직속 _ 폴더는 기본 제외
    assert not any("_휴지통" in g for g in got)                       # 어느 깊이든 제외
    assert not any(".hidden" in g or "._IMG" in g or ".DS_Store" in g for g in got)


def test_underscore_folder_can_be_enabled(tree):
    root, _ = tree
    got = set(reps(scan_tree(str(root), ["_albums"])))
    assert got == {"_albums/b.jpg"}


def test_scope_limits_to_folders(tree):
    root, _ = tree
    got = set(reps(scan_tree(str(root), ["2024"])))
    assert got == {"2024/plain.jpg", nfc("2024/한글사진.jpg")}


def test_scope_folder_in_excluded_name_skipped(tree):
    root, _ = tree
    res = scan_tree(str(root), ["2025/_휴지통"])
    assert not res.groups and res.warnings


def test_organizer_and_trash_dirs_excluded(root):
    make_image(root / "a" / "keep.jpg", 1)
    make_image(root / "_organizer" / "thumbs" / "t.jpg", 2)
    make_image(root / "a" / "_organizer" / "t.jpg", 3)
    make_image(root / "a" / "_삭제예정" / "d.jpg", 4)
    make_image(root / ".Trashes" / "t.jpg", 5)
    assert set(reps(scan_tree(str(root)))) == {"a/keep.jpg"}


def test_list_top_folders_defaults(tree):
    root, _ = tree
    top = {d["rel"]: d["default_checked"] for d in list_top_folders(str(root))}
    assert top == {"2024": True, "2025": True, "_albums": False}


# ------------------------------------------------------------------ 동반 파일 묶기

def test_heic_with_xmp_live_aae(tree):
    root, r = tree
    g = reps(scan_tree(str(root), ["2025"]))[r["heic"]]
    assert g.kind == "photo" and g.has_xmp
    assert roles(g) == [("aae", "IMG_0001.AAE"), ("live", "IMG_0001.MOV"), ("xmp", "IMG_0001.HEIC.xmp")]


def test_edit_and_aae(tree):
    root, r = tree
    res = scan_tree(str(root), ["2025"])
    g = reps(res)[r["jpg2"]]
    assert roles(g) == [("aae", "IMG_0002.AAE"), ("edit", "IMG_E0002.JPG")]
    assert "2025/IMG_E0002.JPG" not in reps(res)                    # 편집본은 단독 항목 아님


def test_raw_jpg_pair(tree):
    root, r = tree
    g = reps(scan_tree(str(root), ["2025"]))[r["jpg3"]]
    assert roles(g) == [("raw", "IMG_0003.DNG")]
    assert "2025/IMG_0003.DNG" not in reps(scan_tree(str(root), ["2025"]))


def test_dup_suffix_names_not_paired_by_stem(tree):
    root, _ = tree
    got = reps(scan_tree(str(root), ["2025"]))
    assert not got["2025/IMG_0005 (1).JPG"].companions
    assert got["2025/IMG_0005 (1).MOV"].kind == "video"


def test_both_xmp_flavours_attach(tree):
    root, _ = tree
    g = reps(scan_tree(str(root), ["2025"]))["2025/IMG_0006.JPG"]
    assert roles(g) == [("xmp", "IMG_0006.JPG.xmp"), ("xmp", "IMG_0006.xmp")]


def test_case_insensitive_companions(tree):
    root, _ = tree
    g = reps(scan_tree(str(root), ["2025"]))["2025/img_0007.jpg"]
    assert roles(g) == [("aae", "IMG_0007.AAE"), ("live", "IMG_0007.mov")]


def test_standalone_video_and_orphan_xmp(tree):
    root, _ = tree
    res = scan_tree(str(root), ["2025"])
    assert reps(res)["2025/Clip.mp4"].kind == "video"
    assert "2025/lonely.xmp" in res.orphans


def test_nfd_filename_pairs_with_nfc_xmp(tree):
    root, _ = tree
    res = scan_tree(str(root), ["2024"])
    g = reps(res)[nfc("2024/한글사진.jpg")]
    assert [x for x in roles(g)] == [("xmp", nfc("한글사진.jpg.xmp"))]
    # 원래 표기 보존: 디스크가 알려 주는 이름 그대로
    on_disk = [n for n in os.listdir(root / "2024") if unicodedata.normalize("NFC", n) == nfc("한글사진.jpg")]
    assert g.rep.name in on_disk


def _fe(name, folder="f"):
    return FileEntry(f"{folder}/{name}", name, 1, 1, split_ext(name)[1])


def test_content_id_pairing_overrides_stem():
    files = [_fe("IMG_1 (1).JPG"), _fe("IMG_1 (1).MOV"), _fe("IMG_9.JPG"), _fe("IMG_9.MOV")]
    cids = {"f/IMG_1 (1).JPG": "A", "f/IMG_1 (1).MOV": "A", "f/IMG_9.JPG": "B", "f/IMG_9.MOV": "C"}
    groups, _ = build_groups(files, cids)
    by = {g.rep.name: g for g in groups}
    assert [e.name for e, r in by["IMG_1 (1).JPG"].companions] == ["IMG_1 (1).MOV"]   # ID 로는 (1) 도 짝
    assert not by["IMG_9.JPG"].companions                                              # ID 가 다르면 짝 아님
    assert by["IMG_9.MOV"].kind == "video"


def test_content_id_one_sided_blocks_stem_rule():
    files = [_fe("A.JPG"), _fe("A.MOV")]
    groups, _ = build_groups(files, {"f/A.JPG": "X", "f/A.MOV": ""})   # MOV 는 메타를 읽었는데 ID 없음
    assert len(groups) == 2


def test_content_id_one_sided_other_unread_keeps_stem_rule():
    """F12: 상대가 아직 메타를 안 읽어 맵에 없으면(ID 모름) stem 규칙으로 짝."""
    files = [_fe("A.JPG"), _fe("A.MOV")]
    groups, _ = build_groups(files, {"f/A.JPG": "X"})
    assert len(groups) == 1 and [r for _, r in groups[0].companions] == ["live"]


def test_two_photos_same_stem_no_stem_live_pair():
    files = [_fe("A.JPG"), _fe("A.HEIC"), _fe("A.MOV")]
    groups, _ = build_groups(files)
    assert all(g.kind != "photo" or not any(r == "live" for _, r in g.companions) for g in groups)


# ------------------------------------------------------------------ qhash

def test_qhash_front_back(tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    n = config.QHASH_BYTES
    body = os.urandom(n) + b"M" * 1000 + os.urandom(n)
    a.write_bytes(body)
    b.write_bytes(body)
    mid = bytearray(body)
    mid[n + 500] = ord("Z")                      # 중간만 다름 -> 같은 지문(의도된 한계)
    c.write_bytes(bytes(mid))
    assert qhash(str(a)) == qhash(str(b)) == qhash(str(c))
    tail = bytearray(body)
    tail[-1] ^= 1
    c.write_bytes(bytes(tail))
    assert qhash(str(a)) != qhash(str(c))
    small = tmp_path / "s"
    small.write_bytes(b"abc")
    assert qhash(str(small)) != qhash(str(a))


# ------------------------------------------------------------------ DB 증분

def rows(db):
    return {r["rel_nfc"]: r for r in db.conn().execute("SELECT * FROM items")}


def test_first_scan_populates(tree, db):
    root, r = tree
    s = scan_into_db(db, str(root))
    got = rows(db)
    assert s.new == len(got) == s.total
    h = got[nfc(r["heic"])]
    assert h["has_xmp"] == 1 and h["kind"] == "photo" and h["ext"] == ".heic" and h["qhash"]
    comp = db.conn().execute("SELECT role FROM companions WHERE item_id=? ORDER BY role", (h["id"],)).fetchall()
    assert [c["role"] for c in comp] == ["aae", "live", "xmp"]
    assert not any("_albums" in k or "_휴지통" in k for k in got)


def test_rescan_is_incremental(tree, db):
    root, r = tree
    scan_into_db(db, str(root))
    s2 = scan_into_db(db, str(root))
    assert s2.new == 0 and s2.changed == 0 and s2.gone == 0 and s2.unchanged == s2.total
    # 변경 감지 + steps 초기화
    iid = rows(db)[nfc(r["jpg2"])]["id"]
    db.conn().execute("INSERT INTO steps(item_id, step, ver) VALUES(?, 'quality', 1)", (iid,))
    make_image(root / r["jpg2"], 999)
    s3 = scan_into_db(db, str(root))
    assert s3.changed == 1 and s3.new == 0
    assert db.conn().execute("SELECT COUNT(*) FROM steps WHERE item_id=?", (iid,)).fetchone()[0] == 0


def test_gone_and_revive(tree, db):
    root, r = tree
    scan_into_db(db, str(root))
    p = root / r["jpg3"]
    data = p.read_bytes()
    st = p.stat()
    p.unlink()
    s = scan_into_db(db, str(root))
    assert s.gone == 1
    assert rows(db)[nfc(r["jpg3"])]["gone"] == 1
    p.write_bytes(data)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    s = scan_into_db(db, str(root))
    assert s.revived == 1 and rows(db)[nfc(r["jpg3"])]["gone"] == 0


def test_scope_outside_not_marked_gone(tree, db):
    root, _ = tree
    scan_into_db(db, str(root), ["2025"])
    scan_into_db(db, str(root), ["2024"])
    assert db.conn().execute("SELECT COUNT(*) FROM items WHERE gone=1").fetchone()[0] == 0
    # 기본 범위로 다시 훑은 뒤 _albums 를 켠 행은 범위 밖이 되어도 gone 아님
    scan_into_db(db, str(root), ["_albums"])
    scan_into_db(db, str(root))
    assert rows(db)["_albums/b.jpg"]["gone"] == 0


def test_move_is_rejoined_without_decision(tree, db):
    root, r = tree
    scan_into_db(db, str(root))
    old = rows(db)[nfc(r["jpg3"])]
    db.set_decision(old["id"], "drop", size=old["size"], mtime=old["mtime"])
    db.conn().execute("INSERT INTO persons(name) VALUES('X')")
    db.conn().execute("INSERT INTO faces(item_id, source, state) VALUES(?, 'auto', 'confirmed')", (old["id"],))
    new_dir = root / "2025" / "moved"
    new_dir.mkdir()
    shutil.move(str(root / r["jpg3"]), str(new_dir / "IMG_0003.JPG"))
    shutil.move(str(root / "2025" / "IMG_0003.DNG"), str(new_dir / "IMG_0003.DNG"))   # 동반 RAW 도 함께
    s = scan_into_db(db, str(root))
    assert [(a, b) for a, b in s.rejoined] == [(r["jpg3"], "2025/moved/IMG_0003.JPG")]
    assert s.new == 0 and s.gone == 0
    got = rows(db)
    assert got["2025/moved/IMG_0003.JPG"]["id"] == old["id"]         # 같은 행을 이어 씀
    assert nfc(r["jpg3"]) not in got
    assert db.get_decision(old["id"]) == "undecided"                 # 결정 승계 안 함
    # F14: 얼굴은 지우지 않고 확정은 제안(carried)으로 내린다
    assert [tuple(x) for x in db.conn().execute("SELECT state, source FROM faces WHERE item_id=?", (old["id"],))] \
        == [("suggested", "carried")]


def test_duplicate_fingerprint_not_rejoined(root, db):
    make_image(root / "a" / "one.jpg", 1)
    scan_into_db(db, str(root))
    old_id = rows(db)["a/one.jpg"]["id"]
    data = (root / "a" / "one.jpg").read_bytes()
    (root / "a" / "one.jpg").unlink()
    (root / "b").mkdir()
    (root / "b" / "x.jpg").write_bytes(data)                          # 같은 내용 새 파일 2개
    (root / "b" / "y.jpg").write_bytes(data)
    s = scan_into_db(db, str(root))
    assert not s.rejoined and s.new == 2 and s.gone == 1
    assert any("여럿" in w for w in s.warnings)
    assert rows(db)["a/one.jpg"]["id"] == old_id and rows(db)["a/one.jpg"]["gone"] == 1


def test_two_gone_one_new_not_rejoined(root, db):
    make_image(root / "a" / "one.jpg", 1)
    data = (root / "a" / "one.jpg").read_bytes()
    (root / "a" / "two.jpg").write_bytes(data)                        # 완전중복 2개
    scan_into_db(db, str(root))
    (root / "a" / "one.jpg").unlink()
    (root / "a" / "two.jpg").unlink()
    (root / "c").mkdir()
    (root / "c" / "n.jpg").write_bytes(data)
    s = scan_into_db(db, str(root))
    assert not s.rejoined and s.new == 1 and s.gone == 2


def test_companion_changes_reflected(tree, db):
    root, r = tree
    scan_into_db(db, str(root))
    (root / "2025" / "IMG_0002.AAE").unlink()
    touch(root / "2025" / "IMG_0002.JPG.xmp", b"<x/>")
    scan_into_db(db, str(root))
    iid = rows(db)[nfc(r["jpg2"])]["id"]
    got = sorted(c["role"] for c in db.conn().execute("SELECT role FROM companions WHERE item_id=?", (iid,)))
    assert got == ["edit", "xmp"]
    assert rows(db)[nfc(r["jpg2"])]["has_xmp"] == 1


def test_file_vanishing_midscan_is_warning(root, db, monkeypatch):
    make_image(root / "a" / "one.jpg", 1)
    import phototidy.scan as sc
    real = sc.qhash

    def boom(path, size=None):
        raise FileNotFoundError(2, "No such file")
    monkeypatch.setattr(sc, "qhash", boom)
    s = scan_into_db(db, str(root))
    monkeypatch.setattr(sc, "qhash", real)
    assert s.new == 0 and s.warnings


def test_cancel_does_not_mark_gone(tree, db):
    root, _ = tree
    scan_into_db(db, str(root))
    s = scan_into_db(db, str(root), cancel=lambda: True)
    assert s.gone == 0


# ------------------------------------------------------------------ 리뷰 지적 수정

def test_scan_into_db_uses_stored_content_ids(root, db):
    make_image(root / "a" / "IMG_1.HEIC", 1)
    touch(root / "a" / "IMG_1.MOV", b"live")
    touch(root / "a" / "IMG_1.xmp", b"<x/>")
    scan_into_db(db, str(root))
    iid = rows(db)["a/IMG_1.HEIC"]["id"]
    assert [r["role"] for r in db.conn().execute("SELECT role FROM companions WHERE item_id=? ORDER BY role", (iid,))] \
        == ["live", "xmp"]                                          # ID 없음 -> stem 규칙으로 짝
    # meta 가 ID 를 채웠는데 MOV 는 다른 ID(별개 동영상) -> 재스캔은 DB ID 로 짝짓기를 풀어야 함
    db.conn().execute("UPDATE items SET content_id='A' WHERE id=?", (iid,))
    db.conn().execute("UPDATE companions SET rel_nfc=rel_nfc")      # 동반 MOV 는 대표의 ID 를 물려받음
    scan_into_db(db, str(root))
    assert [r["role"] for r in db.conn().execute("SELECT role FROM companions WHERE item_id=? ORDER BY role", (iid,))] \
        == ["live", "xmp"]                                          # 같은 ID 라 짝 유지
    # 대표 ID 가 있는데 같은 stem 별개 동영상(자기 ID 가 따로 저장된 항목)이면 동반으로 안 붙는다
    make_image(root / "b" / "IMG_2.HEIC", 2)
    touch(root / "b" / "IMG_2.MOV", b"other")
    scan_into_db(db, str(root))
    ids = {r["rel_nfc"]: r["id"] for r in db.conn().execute("SELECT id, rel_nfc FROM items")}
    db.conn().execute("UPDATE items SET content_id='P' WHERE id=?", (ids["b/IMG_2.HEIC"],))
    db.conn().execute("DELETE FROM companions WHERE rel_nfc='b/IMG_2.MOV'")
    db.conn().execute("INSERT INTO items(rel, rel_nfc, folder, size, mtime, qhash, ext, kind, content_id, "
                      "first_seen, last_seen) VALUES('b/IMG_2.MOV','b/IMG_2.MOV','b',4,1,'zz','.mov','video','Q',1,1)")
    scan_into_db(db, str(root))
    got = {r["rel_nfc"]: r for r in db.conn().execute("SELECT * FROM items")}
    assert got["b/IMG_2.MOV"]["kind"] == "video"
    assert db.conn().execute("SELECT COUNT(*) FROM companions WHERE item_id=? AND role='live'",
                             (ids["b/IMG_2.HEIC"],)).fetchone()[0] == 0


def test_unreadable_folder_rows_not_marked_gone(root, db, monkeypatch):
    make_image(root / "a" / "one.jpg", 1)
    make_image(root / "b" / "two.jpg", 2)
    scan_into_db(db, str(root))
    import phototidy.scan as sc
    real = os.scandir

    def fake(path="."):
        if str(path).endswith("/a"):
            raise PermissionError(13, "Permission denied")
        return real(path)
    monkeypatch.setattr(sc.os, "scandir", fake)
    s = scan_into_db(db, str(root))
    assert s.gone == 0 and rows(db)["a/one.jpg"]["gone"] == 0
    assert any("읽지 못함" in w for w in s.warnings)


def test_missing_scope_folder_rows_not_marked_gone(root, db):
    make_image(root / "a" / "one.jpg", 1)
    scan_into_db(db, str(root), ["a"])
    shutil.rmtree(root / "a")
    s = scan_into_db(db, str(root), ["a"])
    assert s.gone == 0 and rows(db)["a/one.jpg"]["gone"] == 0 and s.warnings


def test_moved_item_not_target_of_rejoin(root, db):
    make_image(root / "a" / "one.jpg", 1)
    scan_into_db(db, str(root))
    old = rows(db)["a/one.jpg"]
    db.conn().execute("INSERT INTO moves(batch, item_id, src, dst, state, at) VALUES('b1', ?, 'a/one.jpg', "
                      "'z/one.jpg', 'done', 1)", (old["id"],))
    data = (root / "a" / "one.jpg").read_bytes()
    (root / "a" / "one.jpg").unlink()
    (root / "n").mkdir()
    (root / "n" / "new.jpg").write_bytes(data)                       # 같은 지문의 새 파일
    s = scan_into_db(db, str(root))
    assert not s.rejoined and s.new == 1
    assert rows(db)["n/new.jpg"]["id"] != old["id"]
