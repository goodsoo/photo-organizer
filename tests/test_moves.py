"""moves.py — 이동·되돌리기·reconcile (P1·P2·P5). 데이터 안전 위주. 합성 파일만 쓴다."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from conftest import XMP_OSXPHOTOS, make_image, touch
from phototidy import config, moves
from phototidy.db import open_db
from phototidy.scan import nfc, scan_into_db

T = config.TRASH_DIRNAME
XMP_PLAIN = XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", "<xmp:Rating>0</xmp:Rating>")
XMP_EMPTY = """<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta>
<?xpacket end="w"?>
"""


# ---------------------------------------------------------------- 도우미


def _seed():
    _seed.n += 1
    return _seed.n


_seed.n = 1000


def img(root: Path, rel: str) -> Path:
    p = root / rel
    make_image(p, _seed())
    return p


def scan(db, root):
    return scan_into_db(db, str(root))


def iid(db, rel: str) -> int:
    r = db.conn().execute("SELECT id FROM items WHERE rel_nfc=?", (nfc(rel),)).fetchone()
    assert r is not None, rel
    return r[0]


def drop(db, root, rel: str) -> int:
    i = iid(db, rel)
    st = os.stat(root / rel)
    db.set_decision(i, "drop", st.st_size, st.st_mtime_ns)
    return i


def group(db, kind: str, ids: list[int], best: int | None = None) -> int:
    with db.transaction() as c:
        g = c.execute("INSERT INTO groups(kind,best) VALUES(?,?)", (kind, best or ids[0])).lastrowid
        for i in ids:
            c.execute("INSERT INTO group_members(group_id,item_id) VALUES(?,?)", (g, i))
    return g


def go(db, root, scope=None):
    b = moves.basket_summary(db, root, scope)
    return b, moves.move_batch(db, root, b["confirm_token"])


def names(d: Path) -> list[str]:
    return sorted(nfc(n) for n in os.listdir(d))


def reasons(res) -> dict[int, str]:
    return {s["item_id"]: s["reason"] for s in res.skipped}


def move_states(db, item_id):
    return sorted(r[0] for r in db.conn().execute("SELECT state FROM moves WHERE item_id=?", (item_id,)))


@pytest.fixture
def bundle_tree(root):
    """동반 파일이 다 있는 사진 하나: HEIC + xmp 2종 + 라이브 MOV + AAE + 편집본 + RAW."""
    y = root / "2025"
    img(root, "2025/IMG_0010.HEIC")
    (y / "IMG_0010.HEIC.xmp").write_text(XMP_PLAIN, "utf-8")
    (y / "IMG_0010.xmp").write_text(XMP_PLAIN, "utf-8")
    touch(y / "IMG_0010.MOV", b"live")
    touch(y / "IMG_0010.AAE", b"<plist/>")
    img(root, "2025/IMG_E0010.HEIC")
    touch(y / "IMG_0010.DNG", b"raw")
    img(root, "2025/keep.jpg")
    return root


# ---------------------------------------------------------------- 단위


def test_suffixed_name_keeps_extensions():
    assert moves.suffixed_name("IMG_1.HEIC", 2) == "IMG_1 (tidy-2).HEIC"
    assert moves.suffixed_name("IMG_1.HEIC.xmp", 2) == "IMG_1 (tidy-2).HEIC.xmp"
    assert moves.suffixed_name("IMG_1.xmp", 3) == "IMG_1 (tidy-3).xmp"
    assert moves.suffixed_name("a.b.jpg", 2) == "a.b (tidy-2).jpg"
    assert moves.suffixed_name("noext", 2) == "noext (tidy-2)"
    assert moves.suffixed_name("x.jpg", None) == "x.jpg"


def test_rename_excl_never_overwrites(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    with pytest.raises(OSError) as e:
        moves._rename_excl(str(a), str(b))
    assert e.value.errno == 17                                  # EEXIST
    assert a.read_bytes() == b"A" and b.read_bytes() == b"B"
    moves._rename_excl(str(a), str(tmp_path / "c"))
    assert not a.exists() and (tmp_path / "c").read_bytes() == b"A"


# ---------------------------------------------------------------- 바구니


def test_basket_counts_and_bundle_move(bundle_tree, db):
    root = bundle_tree
    scan(db, root)
    i = drop(db, root, "2025/IMG_0010.HEIC")
    b = moves.basket_summary(db, root)
    assert b["count"] == 1 and b["ids"] == [i]
    assert b["companions"] == 6                                 # xmp 2 · MOV · AAE · 편집본 · RAW
    assert b["edited_count"] == 1
    assert b["named_faces"] == 1                                # xmp PersonInImage
    assert b["protected_skipped"] == 0
    assert b["bytes"] > 0 and len(b["confirm_token"]) == 32
    res = moves.move_batch(db, root, b["confirm_token"])
    assert res.moved == 1 and res.moved_files == 7 and not res.skipped
    assert names(root / "2025") == ["keep.jpg"]
    assert names(root / T / "2025") == sorted(
        ["IMG_0010.HEIC", "IMG_0010.HEIC.xmp", "IMG_0010.xmp", "IMG_0010.MOV", "IMG_0010.AAE",
         "IMG_E0010.HEIC", "IMG_0010.DNG"])
    assert set(move_states(db, i)) == {"done"}
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    assert man["state"] == "done" and man["batch"] == res.batch
    assert Path(res.manifest).parent == root / T / config.MOVE_BATCHES_DIRNAME
    assert len(man["bundles"][0]["files"]) == 7
    # 이미 옮긴 항목은 바구니에서 빠짐
    assert moves.basket_summary(db, root)["count"] == 0


def test_new_sidecar_after_scan_moves_with_photo(root, db):
    img(root, "2025/a.jpg")
    scan(db, root)
    (root / "2025" / "a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")   # 스캔 뒤 xmp 쓰기로 생김
    drop(db, root, "2025/a.jpg")
    _, res = go(db, root)
    assert res.moved_files == 2
    assert names(root / T / "2025") == ["a.jpg", "a.jpg.xmp"]


def test_protected_not_in_basket_and_rating5_rechecked(root, db):
    img(root, "2025/fav.jpg")
    (root / "2025/fav.jpg.xmp").write_text(XMP_OSXPHOTOS, "utf-8")      # ★5
    img(root, "2025/bad.jpg")
    (root / "2025/bad.jpg.xmp").write_text("<not xml", "utf-8")
    img(root, "2025/later.jpg")
    (root / "2025/later.jpg.xmp").write_text(XMP_PLAIN, "utf-8")
    img(root, "2025/broken_later.jpg")
    scan(db, root)
    for r in ("fav", "bad", "later", "broken_later"):
        drop(db, root, f"2025/{r}.jpg")
    b = moves.basket_summary(db, root)
    assert b["protected_skipped"] == 2 and b["count"] == 2
    # 확인창 뒤 ★5 로 바뀜 / xmp 가 깨짐 → 이동 직전 재확인으로 제외
    (root / "2025/later.jpg.xmp").write_text(XMP_OSXPHOTOS, "utf-8")
    (root / "2025/broken_later.jpg.xmp").write_text("<<garbage", "utf-8")
    res = moves.move_batch(db, root, b["confirm_token"])
    r = reasons(res)
    assert r[iid(db, "2025/later.jpg")] == "protected_rating5"
    assert r[iid(db, "2025/broken_later.jpg")] == "protected_xmp"
    assert res.moved == 0 and res.batch is None
    assert not (root / T / "2025").exists()
    for n in ("fav", "bad", "later", "broken_later"):
        assert (root / "2025" / f"{n}.jpg").exists()


def test_db_rating5_is_protected(root, db):
    img(root, "a.jpg")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    db.conn().execute("UPDATE items SET rating=5 WHERE id=?", (i,))
    b = moves.basket_summary(db, root)
    assert b["count"] == 0 and b["protected_skipped"] == 1


def test_scope_filters_basket(root, db):
    img(root, "2024/a.jpg")
    img(root, "2025/b.jpg")
    scan(db, root)
    drop(db, root, "2024/a.jpg")
    drop(db, root, "2025/b.jpg")
    b, res = go(db, root, ["2025"])
    assert b["count"] == 1 and res.moved == 1
    assert (root / "2024/a.jpg").exists() and not (root / "2025/b.jpg").exists()


# ---------------------------------------------------------------- 토큰


def test_token_unknown_rejected(root, db):
    img(root, "a.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    moves.basket_summary(db, root)
    with pytest.raises(moves.MoveRejected) as e:
        moves.move_batch(db, root, "0" * 32)
    assert e.value.code == "token"
    with pytest.raises(moves.MoveRejected):
        moves.move_batch(db, root, "")
    assert (root / "a.jpg").exists()


def test_token_changed_basket_rejected(root, db):
    img(root, "a.jpg")
    img(root, "b.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    b = moves.basket_summary(db, root)
    drop(db, root, "b.jpg")                                     # 확인 뒤 바구니가 바뀜
    with pytest.raises(moves.MoveRejected) as e:
        moves.move_batch(db, root, b["confirm_token"])
    assert e.value.code == "token_changed"
    assert (root / "a.jpg").exists() and (root / "b.jpg").exists()
    assert db.conn().execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0


def test_token_survives_reopen(root):
    img(root, "a.jpg")
    db = open_db(root, backup=False)
    scan(db, root)
    drop(db, root, "a.jpg")
    tok = moves.basket_summary(db, root)["confirm_token"]
    db.close()
    db2 = open_db(root, backup=False)
    try:
        assert moves.move_batch(db2, root, tok).moved == 1
    finally:
        db2.close()


# ---------------------------------------------------------------- 재검증


def test_changed_after_decision_reset_and_excluded(root, db):
    img(root, "a.jpg")
    img(root, "b.jpg")
    scan(db, root)
    ia = drop(db, root, "a.jpg")
    ib = drop(db, root, "b.jpg")
    b = moves.basket_summary(db, root)
    with open(root / "a.jpg", "ab") as f:                       # 결정 뒤 파일이 바뀜
        f.write(b"more")
    res = moves.move_batch(db, root, b["confirm_token"])
    assert reasons(res) == {ia: "changed"}
    assert res.reset_undecided == [ia]
    assert db.get_decision(ia) == "undecided"
    assert db.get_decision(ib) == "drop"
    assert (root / "a.jpg").exists() and not (root / "b.jpg").exists()


def test_mtime_only_change_also_excluded(root, db):
    img(root, "a.jpg")
    scan(db, root)
    ia = drop(db, root, "a.jpg")
    b = moves.basket_summary(db, root)
    st = os.stat(root / "a.jpg")
    os.utime(root / "a.jpg", ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    res = moves.move_batch(db, root, b["confirm_token"])
    assert reasons(res) == {ia: "changed"} and (root / "a.jpg").exists()


def test_dup_group_all_dropped_rejected(root, db):
    img(root, "2025/a.jpg")
    shutil.copy2(root / "2025/a.jpg", root / "2024_b.jpg")
    img(root, "2025/other.jpg")
    scan(db, root)
    ia = drop(db, root, "2025/a.jpg")
    ib = drop(db, root, "2024_b.jpg")
    io = drop(db, root, "2025/other.jpg")
    group(db, "dup", [ia, ib])
    res = go(db, root)[1]
    assert reasons(res) == {ia: "group_all_dropped", ib: "group_all_dropped"}
    assert res.moved == 1 and not (root / "2025/other.jpg").exists()
    assert (root / "2025/a.jpg").exists() and (root / "2024_b.jpg").exists()


def test_dup_group_counts_already_moved_member(root, db):
    img(root, "a.jpg")
    shutil.copy2(root / "a.jpg", root / "b.jpg")
    img(root, "c.jpg")
    shutil.copy2(root / "c.jpg", root / "d.jpg")
    scan(db, root)
    ia, ib = iid(db, "a.jpg"), iid(db, "b.jpg")
    ic, idd = iid(db, "c.jpg"), iid(db, "d.jpg")
    group(db, "dup", [ia, ib])
    group(db, "burst", [ic, idd])
    drop(db, root, "a.jpg")
    drop(db, root, "c.jpg")
    assert go(db, root)[1].moved == 2                           # 하나씩은 됨
    drop(db, root, "b.jpg")                                     # 남은 마지막 사본
    drop(db, root, "d.jpg")
    res = go(db, root)[1]
    assert reasons(res) == {ib: "group_all_dropped", idd: "group_all_dropped"}
    assert (root / "b.jpg").exists() and (root / "d.jpg").exists()


def test_similar_group_not_guarded(root, db):
    img(root, "a.jpg")
    img(root, "b.jpg")
    scan(db, root)
    ia, ib = drop(db, root, "a.jpg"), drop(db, root, "b.jpg")
    group(db, "similar", [ia, ib])
    assert go(db, root)[1].moved == 2                           # 비슷한 사진은 사진마다 결정(가드 대상 아님)


def test_keeper_missing_rejects_group(root, db, tmp_path):
    img(root, "a.jpg")
    shutil.copy2(root / "a.jpg", root / "b.jpg")
    img(root, "x.jpg")
    shutil.copy2(root / "x.jpg", root / "y.jpg")
    scan(db, root)
    ia, ib = iid(db, "a.jpg"), iid(db, "b.jpg")
    ix, iy = iid(db, "x.jpg"), iid(db, "y.jpg")
    group(db, "dup", [ia, ib])
    group(db, "dup", [ix, iy])
    drop(db, root, "a.jpg")
    drop(db, root, "x.jpg")
    b = moves.basket_summary(db, root)
    os.rename(root / "b.jpg", tmp_path / "gone.jpg")            # 남는 사본이 사라짐
    with open(root / "y.jpg", "ab") as f:                       # 남는 사본 크기가 바뀜
        f.write(b"zz")
    res = moves.move_batch(db, root, b["confirm_token"])
    assert reasons(res) == {ia: "keeper_missing", ix: "keeper_missing"}
    assert (root / "a.jpg").exists() and (root / "x.jpg").exists()
    assert res.batch is None


def test_other_volume_file_rejected(root, db, monkeypatch):
    img(root, "otherdisk/a.jpg")
    img(root, "2024/b.jpg")
    scan(db, root)
    ia = drop(db, root, "otherdisk/a.jpg")
    drop(db, root, "2024/b.jpg")
    real = moves._dev_of
    monkeypatch.setattr(moves, "_dev_of", lambda p: 999 if "otherdisk" in str(p) else real(p))
    res = go(db, root)[1]
    assert reasons(res) == {ia: "other_volume"}
    assert (root / "otherdisk/a.jpg").exists() and not (root / "2024/b.jpg").exists()


def test_trash_on_other_volume_rejects_all(root, db, monkeypatch):
    img(root, "a.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    b = moves.basket_summary(db, root)
    real = moves._dev_of
    monkeypatch.setattr(moves, "_dev_of", lambda p: 999 if T in str(p) else real(p))
    with pytest.raises(moves.MoveRejected) as e:
        moves.move_batch(db, root, b["confirm_token"])
    assert e.value.code == "volume"
    assert (root / "a.jpg").exists()


def test_missing_source_skipped(root, db, tmp_path):
    img(root, "a.jpg")
    scan(db, root)
    ia = drop(db, root, "a.jpg")
    b = moves.basket_summary(db, root)
    os.rename(root / "a.jpg", tmp_path / "away.jpg")
    res = moves.move_batch(db, root, b["confirm_token"])
    assert reasons(res) == {ia: "missing"}


# ---------------------------------------------------------------- 목적지 충돌 · 이름


def test_case_only_collision_suffixes_whole_bundle(root, db):
    img(root, "2025/IMG_0002.JPG")
    (root / "2025/IMG_0002.JPG.xmp").write_text(XMP_EMPTY, "utf-8")
    touch(root / "2025/IMG_0002.AAE", b"<plist/>")
    scan(db, root)
    drop(db, root, "2025/IMG_0002.JPG")
    touch(root / T / "2025" / "img_0002.jpg", b"earlier")       # 대소문자만 다른 기존 파일
    res = go(db, root)[1]
    assert res.moved == 1
    got = names(root / T / "2025")
    assert got == sorted(["img_0002.jpg", "IMG_0002 (tidy-2).JPG", "IMG_0002 (tidy-2).JPG.xmp",
                          "IMG_0002 (tidy-2).AAE"])
    assert (root / T / "2025" / "img_0002.jpg").read_bytes() == b"earlier"


def test_companion_only_collision_and_next_number(root, db):
    img(root, "a.jpg")
    (root / "a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    scan(db, root)
    drop(db, root, "a.jpg")
    touch(root / T / "A.JPG.XMP", b"old xmp")                   # 동반 파일만 충돌
    touch(root / T / "a (tidy-2).jpg", b"old 2")                # 2번도 이미 있음
    go(db, root)
    got = names(root / T)
    assert "a (tidy-3).jpg" in got and "a (tidy-3).jpg.xmp" in got
    assert (root / T / "A.JPG.XMP").read_bytes() == b"old xmp"
    assert (root / T / "a (tidy-2).jpg").read_bytes() == b"old 2"


def test_nfd_source_vs_nfc_existing(root, db):
    nfd = unicodedata.normalize("NFD", "한글사진.jpg")
    make_image(root / "2024" / nfd, _seed())
    scan(db, root)
    drop(db, root, "2024/" + nfd)
    touch(root / T / "2024" / unicodedata.normalize("NFC", "한글사진.jpg"), b"existing")
    res = go(db, root)[1]
    assert res.moved == 1
    got = names(root / T / "2024")
    assert got == sorted([nfc("한글사진.jpg"), nfc("한글사진 (tidy-2).jpg")])
    assert not os.listdir(root / "2024")


def test_two_items_same_batch_case_variants_do_not_collide(root, db, monkeypatch):
    """한 묶음 안에서도 예약한 이름끼리 비교(대소문자 구분 FS 에서 a.jpg·A.jpg 가 같이 있을 때)."""
    img(root, "d1/a.jpg")
    img(root, "d2/a.jpg")
    scan(db, root)
    drop(db, root, "d1/a.jpg")
    drop(db, root, "d2/a.jpg")
    res = go(db, root)[1]
    assert res.moved == 2
    assert names(root / T / "d1") == ["a.jpg"] and names(root / T / "d2") == ["a.jpg"]


# ---------------------------------------------------------------- 실패 · 롤백


def test_mid_bundle_failure_rolls_back_bundle(root, db, monkeypatch):
    img(root, "a.jpg")
    (root / "a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    touch(root / "a.AAE", b"<plist/>")
    img(root, "b.jpg")
    scan(db, root)
    ia = drop(db, root, "a.jpg")
    ib = drop(db, root, "b.jpg")
    real = moves._rename_excl
    calls = {"n": 0}

    def flaky(s, d):
        calls["n"] += 1
        if calls["n"] == 2:                                     # a 묶음의 두 번째 파일에서 실패
            raise OSError(5, "simulated EIO")
        return real(s, d)

    monkeypatch.setattr(moves, "_rename_excl", flaky)
    res = go(db, root)[1]
    assert reasons(res) == {ia: "move_failed"}
    assert res.moved == 1
    assert (root / "a.jpg").exists() and (root / "a.jpg.xmp").exists() and (root / "a.AAE").exists()
    assert not (root / "b.jpg").exists() and (root / T / "b.jpg").exists()
    assert not (root / T / "a.jpg").exists() and not (root / T / "a.AAE").exists()
    assert move_states(db, ia) == []                            # 의도 취소
    assert set(move_states(db, ib)) == {"done"}
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    st = {b["item_id"]: b["status"] for b in man["bundles"]}
    assert st == {ia: "cancelled", ib: "done"}
    assert db.get_decision(ia) == "drop"                        # 결정은 그대로(다시 시도 가능)


class Crash(BaseException):
    pass


def _crash_after(monkeypatch, n_ok: int):
    """rename 을 n_ok 번 성공시킨 뒤 프로세스가 죽은 것처럼 BaseException."""
    real = moves._rename_excl
    calls = {"n": 0}

    def f(s, d):
        if calls["n"] >= n_ok:
            raise Crash()
        calls["n"] += 1
        return real(s, d)

    monkeypatch.setattr(moves, "_rename_excl", f)


def _prepare_crash(root, db, monkeypatch, n_ok, files=("a.jpg",)):
    for f in files:
        if f.endswith(".jpg"):
            img(root, f)
        else:
            (root / f).write_text(XMP_EMPTY, "utf-8")
    scan(db, root)
    i = drop(db, root, files[0])
    b = moves.basket_summary(db, root)
    _crash_after(monkeypatch, n_ok)
    with pytest.raises(Crash):
        moves.move_batch(db, root, b["confirm_token"])
    monkeypatch.undo()
    assert set(move_states(db, i)) == {"intent"}
    return i


def test_reconcile_intent_src_only_cancels(root, db, monkeypatch):
    i = _prepare_crash(root, db, monkeypatch, 0)
    out = moves.reconcile(db, root)
    assert [o["kind"] for o in out] == ["intent_cancelled"]
    assert move_states(db, i) == [] and (root / "a.jpg").exists()
    assert moves.basket_summary(db, root)["count"] == 1        # 다시 바구니에


def test_reconcile_intent_dst_only_marks_done(root, db, monkeypatch):
    i = _prepare_crash(root, db, monkeypatch, 0)
    # rename 은 끝났는데 done 기록 전에 죽은 상태
    os.rename(root / "a.jpg", root / T / "a.jpg")
    out = moves.reconcile(db, root)
    assert [o["kind"] for o in out] == ["intent_completed"]
    assert set(move_states(db, i)) == {"done"} and (root / T / "a.jpg").exists()


def test_reconcile_intent_both_warns(root, db, monkeypatch):
    i = _prepare_crash(root, db, monkeypatch, 0)
    (root / T).mkdir(exist_ok=True)
    shutil.copy2(root / "a.jpg", root / T / "a.jpg")
    out = moves.reconcile(db, root)
    assert [(o["kind"], o["level"]) for o in out] == [("intent_both", "warn")]
    assert set(move_states(db, i)) == {"intent"}
    assert (root / "a.jpg").exists() and (root / T / "a.jpg").exists()


def test_reconcile_intent_neither_warns(root, db, monkeypatch, tmp_path):
    i = _prepare_crash(root, db, monkeypatch, 0)
    os.rename(root / "a.jpg", tmp_path / "elsewhere.jpg")
    out = moves.reconcile(db, root)
    assert [(o["kind"], o["level"]) for o in out] == [("intent_neither", "warn")]
    assert set(move_states(db, i)) == {"intent"}


def test_reconcile_partial_bundle_rolled_back(root, db, monkeypatch):
    i = _prepare_crash(root, db, monkeypatch, 1, files=("a.jpg", "a.jpg.xmp"))
    assert len(os.listdir(root / T)) >= 2                       # .batches + 옮겨진 파일 하나
    out = moves.reconcile(db, root)
    assert [o["kind"] for o in out] == ["intent_partial_rolled_back"]
    assert (root / "a.jpg").exists() and (root / "a.jpg.xmp").exists()
    assert move_states(db, i) == []


def test_reconcile_done_but_emptied_is_info(root, db, tmp_path):
    img(root, "a.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    res = go(db, root)[1]
    os.rename(root / T / "a.jpg", tmp_path / "emptied.jpg")     # 캡틴이 휴지통 비움
    out = moves.reconcile(db, root)
    assert out == [{"kind": "emptied", "level": "info", "batch": res.batch, "count": 1,
                    "message": out[0]["message"]}]
    assert moves.reconcile(db, root)[0]["kind"] == "emptied"    # 반복해도 오류 아님


# ---------------------------------------------------------------- 되돌리기


def test_undo_restores_bundle_and_resets_decision(bundle_tree, db):
    root = bundle_tree
    scan(db, root)
    i = drop(db, root, "2025/IMG_0010.HEIC")
    before = names(root / "2025")
    res = go(db, root)[1]
    u = moves.undo_batch(db, root, res.batch)
    assert u.restored == 1 and u.restored_files == 7 and not u.failed
    assert names(root / "2025") == before
    assert db.get_decision(i) == "undecided"
    assert set(move_states(db, i)) == {"undone"}
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    assert man["state"] == "undone" and man["undo"][0]["how"] == "db"
    assert moves.undo_batch(db, root, res.batch).restored == 0  # 두 번 되돌려도 무해


def test_undo_with_original_place_taken_suffixes_bundle(root, db):
    img(root, "2025/IMG_1.JPG")
    (root / "2025/IMG_1.JPG.xmp").write_text(XMP_EMPTY, "utf-8")
    scan(db, root)
    i = drop(db, root, "2025/IMG_1.JPG")
    res = go(db, root)[1]
    touch(root / "2025" / "img_1.jpg", b"new one")              # 원위치에 (대소문자만 다른) 새 파일
    u = moves.undo_batch(db, root, res.batch)
    assert u.restored == 1 and u.items[0]["suffixed"]
    got = names(root / "2025")
    assert got == sorted(["img_1.jpg", "IMG_1 (tidy-2).JPG", "IMG_1 (tidy-2).JPG.xmp"])
    assert (root / "2025" / "img_1.jpg").read_bytes() == b"new one"
    assert db.get_decision(i) == "undecided"


def test_undo_recreates_missing_parent_folder(root, db):
    img(root, "2025/sub/a.jpg")
    scan(db, root)
    drop(db, root, "2025/sub/a.jpg")
    res = go(db, root)[1]
    os.rmdir(root / "2025/sub")
    moves.undo_batch(db, root, res.batch)
    assert (root / "2025/sub/a.jpg").exists()


def test_undo_partially_emptied(root, db, tmp_path):
    img(root, "a.jpg")
    img(root, "b.jpg")
    scan(db, root)
    ia, ib = drop(db, root, "a.jpg"), drop(db, root, "b.jpg")
    res = go(db, root)[1]
    os.rename(root / T / "a.jpg", tmp_path / "x.jpg")
    u = moves.undo_batch(db, root, res.batch)
    assert u.restored == 1 and [m["item_id"] for m in u.missing] == [ia]
    assert (root / "b.jpg").exists()
    assert db.get_decision(ib) == "undecided" and db.get_decision(ia) == "drop"


def test_undo_from_manifest_without_db_then_reconcile(root):
    img(root, "2025/a.jpg")
    (root / "2025/a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    img(root, "2025/b.jpg")
    db = open_db(root, backup=False)
    scan(db, root)
    ia = drop(db, root, "2025/a.jpg")
    drop(db, root, "2025/b.jpg")
    res = go(db, root)[1]
    db.close()
    os.rename(root / config.ORGANIZER_DIRNAME, root.parent / "db-away")   # DB 없음
    u = moves.undo_from_manifest(root, res.manifest)
    assert u.restored == 2 and u.restored_files == 3
    assert names(root / "2025") == ["a.jpg", "a.jpg.xmp", "b.jpg"]
    assert moves.undo_from_manifest(root, res.manifest).restored == 0   # 다시 해도 무해
    os.rename(root.parent / "db-away", root / config.ORGANIZER_DIRNAME)
    db = open_db(root, backup=False)
    try:
        out = moves.reconcile(db, root)
        assert [o["kind"] for o in out] == ["manifest_undo_applied"]
        assert set(move_states(db, ia)) == {"undone"}
        assert db.get_decision(ia) == "undecided"
    finally:
        db.close()


def test_undo_from_manifest_skips_cancelled_and_resized(root, db, monkeypatch):
    img(root, "a.jpg")
    (root / "a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    img(root, "b.jpg")
    scan(db, root)
    ia = drop(db, root, "a.jpg")
    drop(db, root, "b.jpg")
    real = moves._rename_excl
    calls = {"n": 0}

    def flaky(s, d):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(5, "EIO")
        return real(s, d)

    monkeypatch.setattr(moves, "_rename_excl", flaky)
    res = go(db, root)[1]
    monkeypatch.undo()
    assert reasons(res) == {ia: "move_failed"}
    # 나중에 같은 이름으로 다른 파일이 휴지 쪽에 생김 → 크기가 달라 되돌리지 않음
    (root / T / "b.jpg").rename(root / T / "b-real.jpg")
    touch(root / T / "b.jpg", b"different")
    u = moves.undo_from_manifest(root, res.manifest)
    assert u.restored == 0
    assert (root / T / "b.jpg").read_bytes() == b"different"
    assert (root / "a.jpg").exists()


# ---------------------------------------------------------------- 표시용 개수


def test_basket_info_only_here_and_named_faces(root, db):
    img(root, "2025/a.jpg")
    (root / "2025/a.jpg.xmp").write_text(XMP_PLAIN, "utf-8")    # 인물·키워드 있음
    shutil.copy2(root / "2025/a.jpg", root / "2025/a_copy.jpg")  # 정보 없는 남는 사본
    img(root, "2025/n.jpg")
    scan(db, root)
    ia, ic = iid(db, "2025/a.jpg"), iid(db, "2025/a_copy.jpg")
    group(db, "dup", [ic, ia])
    drop(db, root, "2025/a.jpg")
    i_n = drop(db, root, "2025/n.jpg")
    with db.transaction() as c:
        pid = c.execute("INSERT INTO persons(name) VALUES('홍길동')").lastrowid
        c.execute("INSERT INTO faces(item_id,person_id,source,state) VALUES(?,?,'manual','confirmed')", (i_n, pid))
    b = moves.basket_summary(db, root)
    assert b["info_only_here_count"] == 1
    assert b["named_faces"] == 2


def test_gone_items_not_moved(root, db, tmp_path):
    img(root, "a.jpg")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    db.conn().execute("UPDATE items SET gone=1 WHERE id=?", (i,))
    b = moves.basket_summary(db, root)
    assert b["count"] == 0 and b["gone_skipped"] == 1


# ---------------------------------------------------------------- 실제 HFS+ (대소문자 무시) 볼륨 통합


def _hdiutil_ok() -> bool:
    return sys.platform == "darwin" and shutil.which("hdiutil") is not None and not os.environ.get("PHOTOTIDY_NO_HFS")


@pytest.mark.skipif(not _hdiutil_ok(), reason="hdiutil 없음(또는 PHOTOTIDY_NO_HFS)")
def test_hfs_integration_case_insensitive_volume(tmp_path):
    dmg = tmp_path / "t.dmg"
    mnt = tmp_path / "mnt"
    mnt.mkdir()
    r = subprocess.run(["hdiutil", "create", "-size", "50m", "-fs", "HFS+", "-volname", "tidytest", str(dmg)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"hdiutil create 실패: {r.stderr.strip()}")
    r = subprocess.run(["hdiutil", "attach", "-nobrowse", "-mountpoint", str(mnt), str(dmg)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"hdiutil attach 실패: {r.stderr.strip()}")
    try:
        root = mnt / "사진"
        root.mkdir()
        nfd_name = unicodedata.normalize("NFD", "가족사진.JPG")
        make_image(root / "2025" / nfd_name, 7)
        (root / "2025" / (nfd_name + ".xmp")).write_text(XMP_EMPTY, "utf-8")
        make_image(root / "2025" / "IMG_9857.JPG", 8)
        touch(root / "2025" / "IMG_9857.mov", b"live")
        db = open_db(root, backup=False)
        try:
            scan_into_db(db, str(root))
            drop(db, root, "2025/" + nfd_name)
            i2 = drop(db, root, "2025/IMG_9857.JPG")
            # 대소문자·정규화만 다른 기존 파일이 휴지 쪽에 있음
            touch(root / T / "2025" / unicodedata.normalize("NFC", "가족사진.jpg"), b"old")
            touch(root / T / "2025" / "img_9857.MOV", b"old mov")
            res = go(db, root)[1]
            assert res.moved == 2, res
            got = names(root / T / "2025")
            assert nfc("가족사진 (tidy-2).JPG") in got and nfc("가족사진 (tidy-2).JPG.xmp") in got
            assert "IMG_9857 (tidy-2).JPG" in got and "IMG_9857 (tidy-2).mov" in got
            assert (root / T / "2025" / "img_9857.MOV").read_bytes() == b"old mov"
            # 되돌리기: 원위치에 대소문자만 다른 새 파일
            touch(root / "2025" / "img_9857.jpg", b"newer")
            u = moves.undo_batch(db, root, res.batch)
            assert u.restored == 2 and not u.failed
            got = names(root / "2025")
            assert "IMG_9857 (tidy-2).JPG" in got and "img_9857.jpg" in got
            assert nfc("가족사진.JPG") in got
            assert db.get_decision(i2) == "undecided"
        finally:
            db.close()
    finally:
        subprocess.run(["hdiutil", "detach", str(mnt), "-force"], capture_output=True)


# ---------------------------------------------------------------- 리뷰 후속 (F3)


def test_dst_dir_fullfsynced_before_done_commit(root, db, monkeypatch):
    img(root, "2025/sub/a.jpg")
    (root / "2025/sub/a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    scan(db, root)
    i = drop(db, root, "2025/sub/a.jpg")
    b = moves.basket_summary(db, root)
    seen = []
    real = moves.fullfsync_dir

    def spy(p):
        seen.append((os.path.realpath(str(p)), tuple(move_states(db, i))))
        return real(p)

    monkeypatch.setattr(moves, "fullfsync_dir", spy)
    res = moves.move_batch(db, root, b["confirm_token"])
    assert res.moved == 1
    dst_dir = os.path.realpath(str(root / T / "2025/sub"))
    states = [s for p, s in seen if p == dst_dir]
    assert states and set(states[0]) == {"intent"}              # done 커밋 전에 목적지 폴더 fsync


def test_reconcile_done_dst_missing_but_src_same_size_is_undone(root, db):
    img(root, "a.jpg")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    res = go(db, root)[1]
    os.rename(root / T / "a.jpg", root / "a.jpg")               # 실제로는 안 옮겨짐/누가 되돌림
    out = moves.reconcile(db, root)
    assert [(o["kind"], o["batch"], o["count"]) for o in out] == [("restored_detected", res.batch, 1)]
    assert set(move_states(db, i)) == {"undone"}
    assert db.get_decision(i) == "undecided"
    assert moves.reconcile(db, root) == []


def test_reconcile_done_src_different_size_is_emptied(root, db, tmp_path):
    img(root, "a.jpg")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    go(db, root)
    os.rename(root / T / "a.jpg", tmp_path / "gone.jpg")
    touch(root / "a.jpg", b"another file")                      # 같은 이름, 다른 크기
    out = moves.reconcile(db, root)
    assert [o["kind"] for o in out] == ["emptied"]
    assert set(move_states(db, i)) == {"done"} and db.get_decision(i) == "drop"


def test_undo_crash_after_rename_reconciled_with_suffix(root, db, monkeypatch):
    img(root, "2025/IMG_1.JPG")
    (root / "2025/IMG_1.JPG.xmp").write_text(XMP_EMPTY, "utf-8")
    scan(db, root)
    i = drop(db, root, "2025/IMG_1.JPG")
    res = go(db, root)[1]
    touch(root / "2025" / "IMG_1.JPG", b"new one")              # 원위치 점유 → 접미사로 되돌림

    def boom(*a, **k):
        raise Crash()

    monkeypatch.setattr(moves, "_reset_undecided", boom)        # 파일은 옮겼는데 DB 반영 전에 죽음
    with pytest.raises(Crash):
        moves.undo_batch(db, root, res.batch)
    monkeypatch.undo()
    assert (root / "2025" / "IMG_1 (tidy-2).JPG").exists()
    assert set(move_states(db, i)) == {"done"}
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    assert [u["state"] for u in man["undo"]] == ["intent"]
    out = moves.reconcile(db, root)
    assert [(o["kind"], o["count"]) for o in out] == [("manifest_undo_applied", 2)]
    assert set(move_states(db, i)) == {"undone"} and db.get_decision(i) == "undecided"
    r = db.conn().execute("SELECT rel, rel_nfc FROM items WHERE id=?", (i,)).fetchone()
    assert r["rel"] == "2025/IMG_1 (tidy-2).JPG" and r["rel_nfc"] == "2025/IMG_1 (tidy-2).JPG"
    # 매니페스트만으로 다시 되돌려도 이미 된 것은 건드리지 않음(intent 기록 확정)
    u = moves.undo_from_manifest(root, res.manifest)
    assert u.restored == 0
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    assert all(x["state"] == "done" for x in man["undo"]) and man["state"] == "undone"


def test_undo_suffixed_updates_item_and_companion_rel(root, db):
    img(root, "2025/IMG_1.JPG")
    touch(root / "2025/IMG_1.AAE", b"<plist/>")
    scan(db, root)
    i = drop(db, root, "2025/IMG_1.JPG")
    assert [r["rel"] for r in moves._companions(db, i)] == ["2025/IMG_1.AAE"]
    res = go(db, root)[1]
    touch(root / "2025" / "img_1.jpg", b"new one")
    touch(root / "2025" / "IMG_1.AAE", b"other aae")
    u = moves.undo_batch(db, root, res.batch)
    assert u.restored == 1 and u.items[0]["suffixed"]
    r = db.conn().execute("SELECT rel, rel_nfc FROM items WHERE id=?", (i,)).fetchone()
    assert r["rel"] == "2025/IMG_1 (tidy-2).JPG" and (root / r["rel"]).exists()
    comp = [x["rel"] for x in moves._companions(db, i)]
    assert comp == ["2025/IMG_1 (tidy-2).AAE"] and (root / comp[0]).exists()
    # 다시 버림 → 옮기기도 새 경로로 동작
    drop(db, root, "2025/IMG_1 (tidy-2).JPG")
    res2 = go(db, root)[1]
    assert res2.moved == 1 and res2.moved_files == 2


def test_undo_rep_emptied_skips_whole_bundle(root, db, tmp_path):
    img(root, "a.jpg")
    (root / "a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    res = go(db, root)[1]
    os.rename(root / T / "a.jpg", tmp_path / "emptied.jpg")     # 대표만 비워짐
    u = moves.undo_batch(db, root, res.batch)
    assert u.restored == 0 and any("대표 파일" in w for w in u.warnings)
    assert (root / T / "a.jpg.xmp").exists() and not (root / "a.jpg.xmp").exists()
    assert db.get_decision(i) == "drop" and set(move_states(db, i)) == {"done"}
    u2 = moves.undo_from_manifest(root, res.manifest)
    assert u2.restored == 0 and (root / T / "a.jpg.xmp").exists()


def test_raw_companion_sidecar_after_scan_moves_too(root, db):
    img(root, "2025/a.jpg")
    touch(root / "2025/a.DNG", b"raw")
    scan(db, root)
    i = drop(db, root, "2025/a.jpg")
    assert [r["role"] for r in moves._companions(db, i)] == ["raw"]
    (root / "2025/a.DNG.xmp").write_text(XMP_EMPTY, "utf-8")    # 스캔 뒤 RAW 에 xmp 가 생김
    (root / "2025/a.jpg.xmp").write_text(XMP_EMPTY, "utf-8")
    _, res = go(db, root)
    assert res.moved == 1 and res.moved_files == 4
    assert names(root / T / "2025") == ["a.DNG", "a.DNG.xmp", "a.jpg", "a.jpg.xmp"]
    assert not os.listdir(root / "2025")


def test_trash_dir_not_created_until_real_move(root, db, tmp_path):
    img(root, "a.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    b = moves.basket_summary(db, root)
    assert not (root / T).exists()                              # 바구니 열기
    with pytest.raises(moves.MoveRejected):
        moves.move_batch(db, root, "nope")
    assert not (root / T).exists()                              # 토큰 거부
    os.rename(root / "a.jpg", tmp_path / "away.jpg")
    res = moves.move_batch(db, root, b["confirm_token"])
    assert res.moved == 0 and not (root / T).exists()           # 전부 제외
    os.rename(tmp_path / "away.jpg", root / "a.jpg")
    res = go(db, root)[1]
    assert res.moved == 1 and (root / T / "a.jpg").exists()


def test_trash_on_other_volume_rejected_after_create_leaves_no_dir(root, db, monkeypatch):
    img(root, "a.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    b = moves.basket_summary(db, root)
    real = moves._dev_of
    monkeypatch.setattr(moves, "_dev_of", lambda p: 999 if T in str(p) else real(p))
    with pytest.raises(moves.MoveRejected) as e:
        moves.move_batch(db, root, b["confirm_token"])
    assert e.value.code == "volume" and not (root / T).exists()
    assert db.conn().execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0


def test_concurrent_moves_serialized_dup_group_guard(root, db, monkeypatch):
    """서로 다른 범위의 바구니 두 개가 동시에 완전중복 묶음 양쪽을 옮기려 하면 하나만 옮겨진다."""
    import threading
    img(root, "x/a.jpg")
    (root / "y").mkdir()
    shutil.copy2(root / "x/a.jpg", root / "y/a.jpg")
    scan(db, root)
    ia, ib = drop(db, root, "x/a.jpg"), drop(db, root, "y/a.jpg")
    group(db, "dup", [ia, ib])
    tx = moves.basket_summary(db, root, ["x"])["confirm_token"]
    ty = moves.basket_summary(db, root, ["y"])["confirm_token"]
    real = moves._pick_suffix                                   # 가드 통과 뒤 · intent 기록 전
    gate = threading.Event()

    def slow(*a, **k):
        gate.set()
        import time as _t
        _t.sleep(0.3)                                           # 잠금이 없으면 이 사이 다른 쪽이 가드를 통과
        return real(*a, **k)

    monkeypatch.setattr(moves, "_pick_suffix", slow)
    results = {}

    def run(name, tok):
        results[name] = moves.move_batch(db, root, tok)

    t1 = threading.Thread(target=run, args=("x", tx))
    t1.start()
    gate.wait(5)
    t2 = threading.Thread(target=run, args=("y", ty))
    t2.start()
    t1.join(10)
    t2.join(10)
    assert results["x"].moved == 1
    assert results["y"].moved == 0 and reasons(results["y"]) == {ib: "group_all_dropped"}
    assert (root / "y/a.jpg").exists()


# ---------------------------------------------------------------- F4 리뷰 후속


def test_reconcile_same_size_but_different_mtime_is_emptied(root, db, tmp_path):
    """휴지 쪽 파일을 캡틴이 비운 뒤 원위치에 같은 크기의 다른 파일이 생기면 '되돌려짐'이 아니라 '캡틴이 비움'."""
    img(root, "a.jpg")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    res = go(db, root)[1]
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    assert isinstance(man["bundles"][0]["files"][0]["mtime"], int)
    os.rename(root / T / "a.jpg", tmp_path / "emptied.jpg")
    shutil.copyfile(tmp_path / "emptied.jpg", root / "a.jpg")             # 같은 크기, 새 mtime
    st = os.stat(root / "a.jpg")
    os.utime(root / "a.jpg", ns=(st.st_atime_ns, st.st_mtime_ns + 10 * 10**9))
    out = moves.reconcile(db, root)
    assert [o["kind"] for o in out] == ["emptied"]
    assert db.get_decision(i) == "drop"


def test_reconcile_same_size_same_mtime_is_restored(root, db):
    img(root, "a.jpg")
    scan(db, root)
    i = drop(db, root, "a.jpg")
    res = go(db, root)[1]
    os.rename(root / T / "a.jpg", root / "a.jpg")                         # 손으로 되돌림(mtime 유지)
    out = moves.reconcile(db, root)
    assert [o["kind"] for o in out] == ["restored_detected"] and o_batch(out) == res.batch
    assert db.get_decision(i) == "undecided"


def o_batch(out):
    return out[0]["batch"]


def test_reconcile_skips_mtime_when_manifest_has_none(root, db, tmp_path):
    """옛 매니페스트(mtime 없음)면 DB mtime 으로 대신 비교하지 않고 크기만 본다(F5)."""
    img(root, "a.jpg")
    scan(db, root)
    drop(db, root, "a.jpg")
    res = go(db, root)[1]
    man = json.loads(Path(res.manifest).read_text("utf-8"))
    for b in man["bundles"]:
        for f in b["files"]:
            f.pop("mtime", None)                                         # 옛 매니페스트
    Path(res.manifest).write_text(json.dumps(man), "utf-8")
    os.rename(root / T / "a.jpg", tmp_path / "x.jpg")
    shutil.copyfile(tmp_path / "x.jpg", root / "a.jpg")
    st = os.stat(root / "a.jpg")
    os.utime(root / "a.jpg", ns=(st.st_atime_ns, st.st_mtime_ns + 10 * 10**9))
    assert [o["kind"] for o in moves.reconcile(db, root)] != ["emptied"]
    assert db.conn().execute("SELECT state FROM moves").fetchone()[0] == "undone"


def test_undo_prunes_empty_trash_folders_keeps_batches(root, db):
    img(root, "2025/sub/deep/a.jpg")
    img(root, "2025/keep/b.jpg")
    scan(db, root)
    drop(db, root, "2025/sub/deep/a.jpg")
    res1 = go(db, root)[1]
    drop(db, root, "2025/keep/b.jpg")
    go(db, root)
    assert (root / T / "2025/sub/deep/a.jpg").exists()
    moves.undo_batch(db, root, res1.batch)
    assert not (root / T / "2025/sub").exists()                          # 빈 폴더 정리
    assert (root / T / "2025/keep/b.jpg").exists()                       # 남은 파일 폴더는 그대로
    assert (root / T / ".batches").is_dir() and (root / T).is_dir()
    assert (root / "2025/sub/deep/a.jpg").exists()


def test_undo_from_manifest_prunes_empty_trash_folders(root, db):
    img(root, "x/a.jpg")
    scan(db, root)
    drop(db, root, "x/a.jpg")
    res = go(db, root)[1]
    moves.undo_from_manifest(root, res.manifest)
    assert not (root / T / "x").exists() and (root / T / ".batches").is_dir()


def test_scan_after_move_done_is_gone_and_undo_restores(root, db):
    """이동을 마친(done) 항목은 다음 스캔에서 gone=1, 되돌리면 gone=0(F5 — F4 예외를 intent 로 좁힘)."""
    img(root, "2025/a.jpg")
    scan(db, root)
    i = drop(db, root, "2025/a.jpg")
    res = go(db, root)[1]
    scan(db, root)
    gone = lambda: db.conn().execute("SELECT gone FROM items WHERE id=?", (i,)).fetchone()[0]  # noqa: E731
    assert gone() == 1
    u = moves.undo_batch(db, root, res.batch)
    assert u.restored == 1 and gone() == 0
    scan(db, root)
    assert gone() == 0


def test_scan_during_move_intent_not_gone(root, db):
    """이동 도중(intent) 항목은 원위치에 없어도 gone 표시 안 함(reconcile 몫)."""
    img(root, "2025/a.jpg")
    scan(db, root)
    i = iid(db, "2025/a.jpg")
    (root / "_삭제예정").mkdir(exist_ok=True)
    os.rename(root / "2025/a.jpg", root / "_삭제예정/a.jpg")
    with db.transaction() as tx:
        tx.execute("INSERT INTO moves(batch,item_id,src,dst,state,at) VALUES('b',?,?,?,'intent',0)",
                   (i, "2025/a.jpg", "_삭제예정/a.jpg"))
    scan(db, root)
    assert db.conn().execute("SELECT gone FROM items WHERE id=?", (i,)).fetchone()[0] == 0
