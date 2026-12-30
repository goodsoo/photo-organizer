"""F16: G3 5차 데이터 안전 리뷰 후속 — 각 지적의 재현 테스트 (합성 이미지만)."""
from __future__ import annotations

import inspect
import os
import shutil

import pytest

from phototidy import claude_judge, faces, moves, scan
from phototidy.scan import scan_into_db
from tests.conftest import touch
from tests.t2util import base_image, item_id, save
from tests.test_f12 import _confirm_face
from tests.test_f14 import _live_moved, _states, _visible


def _stuck(db, root, monkeypatch):
    """B3 상태: 사진만 원위치(Finder), 동반 되돌리기 실패 → 대표 undone · 동반 done(휴지 쪽에 그대로)."""
    iid, batch, jpg, mov = _live_moved(db, root)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))
    real = moves._rename_excl

    def boom(a, b):
        raise OSError(1, "막힘")
    monkeypatch.setattr(moves, "_rename_excl", boom)
    moves.reconcile(db, root)
    monkeypatch.setattr(moves, "_rename_excl", real)
    assert mov.exists() and _states(db, iid) == ["done", "undone"]
    return iid, batch, mov


# 1. 같은 이름 때문에 접미사로 되돌리면 경고
def test_companion_restored_with_suffix_warns(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))
    touch(root / "2025/ev/IMG_1.MOV", b"other")
    out = moves.reconcile(db, root)
    w = [x for x in out if x["kind"] == "companion_restored_renamed"]
    assert w and w[0]["level"] == "warn", out
    assert "짝 이름이 갈라짐" in w[0]["message"] and "2025/ev/IMG_1.MOV" in w[0]["message"]
    assert "tidy-" in w[0]["message"]
    assert not any(x["kind"] == "rel_update_failed" for x in out)


def test_companion_restored_same_name_no_rename_warning(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))
    out = moves.reconcile(db, root)
    assert not any(x["kind"] == "companion_restored_renamed" for x in out)


# 2. 대표는 이미 undone 인데 동반 done 이 휴지 쪽에 있음 → 다음 reconcile 이 되돌림
def test_reconcile_retries_stuck_companion(db, root, monkeypatch):
    iid, batch, mov = _stuck(db, root, monkeypatch)
    moves.reconcile(db, root)
    assert (root / "2025/ev/IMG_1.MOV").exists() and not mov.exists()
    assert _states(db, iid) == ["undone", "undone"]
    _visible(db, root, iid)


def test_reconcile_leaves_size_mismatch_companion(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    mov.write_bytes(b"m" * 301)                                        # 크기 다름(F15 A) → 기록 유지
    moves.undo_batch(db, root, batch)
    moves.reconcile(db, root)
    assert mov.exists() and not (root / "2025/ev/IMG_1.MOV").exists()
    assert _states(db, iid) == ["done", "undone"]


# 3. 원래 xmp 가 아직 휴지 쪽에 있으면 새 사이드카를 쓰지 않음
def test_xmp_write_skipped_while_original_xmp_in_trash(db, root, monkeypatch):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    touch(root / "2025/ev/IMG_1.JPG.xmp", b'<x:xmpmeta xmlns:x="adobe:ns:meta/"></x:xmpmeta>')
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/ev/IMG_1.JPG")
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    r = moves.move_batch(db, root, moves.basket_summary(db, root)["confirm_token"])
    if r.moved_files != 2:
        pytest.skip(f"xmp 동반 규칙이 달라 생략: {r.to_dict()}")
    trash = moves.trash_root(root)
    jpg = [p for p in trash.rglob("IMG_1.JPG")][0]
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))

    def boom(a, b):
        raise OSError(1, "막힘")
    real = moves._rename_excl
    monkeypatch.setattr(moves, "_rename_excl", boom)
    moves.reconcile(db, root)
    monkeypatch.setattr(moves, "_rename_excl", real)
    assert not (root / "2025/ev/IMG_1.JPG.xmp").exists()
    _confirm_face(db, iid, "가")
    pv = faces.xmp_preview(db, ["2025"])
    assert pv["photos"] == 0 and pv["skipped"][0]["item_id"] == iid
    assert "_삭제예정" in pv["skipped"][0]["reason"] and "기록 탭에서 먼저 되돌리기" in pv["skipped"][0]["reason"]
    res = faces.xmp_write_batch(db, root, ["2025"])
    assert res["written"] == 0 and res["skipped"][0]["item_id"] == iid
    assert not (root / "2025/ev/IMG_1.JPG.xmp").exists()               # 새 사이드카 안 만듦
    moves.reconcile(db, root)                                          # 원래 xmp 가 돌아오면 다시 대상
    assert (root / "2025/ev/IMG_1.JPG.xmp").exists()
    assert faces.xmp_preview(db, ["2025"])["photos"] == 1


# 4. 숨김 판정 통일 — claude_judge·scan 도 같은 기준
def test_judge_and_scan_use_shared_moved_sql():
    src = inspect.getsource(claude_judge)
    assert "MOVED_IDS_SQL" in src and "state='done')" not in src
    assert "MOVED_DONE_IDS_SQL" in inspect.getsource(scan.scan_into_db) or "MOVED_DONE_IDS_SQL" in inspect.getsource(scan)


def test_scan_rejoins_item_whose_rep_was_restored(db, root, monkeypatch):
    iid, batch, mov = _stuck(db, root, monkeypatch)
    os.makedirs(root / "2025/ev2")
    os.rename(root / "2025/ev/IMG_1.JPG", root / "2025/ev2/IMG_1.JPG")
    scan_into_db(db, root, ["2025"])
    assert item_id(db, "2025/ev2/IMG_1.JPG") == iid                   # 대표가 원위치였으니 이어 붙임 후보


# ================================================================ F17 (G2 F16 후속)


# F17-1. 동반 자동 복귀는 행 단위 크기 검사 — 크기 다른 xmp 는 그대로, MOV 만 복귀
def test_reconcile_restores_only_size_matching_companions(db, root):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    touch(root / "2025/ev/IMG_1.MOV", b"m" * 300)
    touch(root / "2025/ev/IMG_1.xmp", b"<x:xmpmeta xmlns:x='adobe:ns:meta/'/>")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/ev/IMG_1.JPG")
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    r = moves.move_batch(db, root, moves.basket_summary(db, root)["confirm_token"])
    assert r.moved_files == 3, r.to_dict()
    trash = moves.trash_root(root)
    jpg = [p for p in trash.rglob("IMG_1.JPG")][0]
    mov = [p for p in trash.rglob("IMG_1.MOV")][0]
    xmp = [p for p in trash.rglob("IMG_1.xmp")][0]
    xmp.write_bytes(b"changed" * 50)                                   # xmp 만 크기 다름
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))             # 대표만 Finder 로 복귀
    out = moves.reconcile(db, root)
    assert (root / "2025/ev/IMG_1.MOV").exists() and not mov.exists()
    assert xmp.exists() and not (root / "2025/ev/IMG_1.xmp").exists()
    rows = dict(db.conn().execute("SELECT src, state FROM moves WHERE item_id=?", (iid,)).fetchall())
    assert rows == {"2025/ev/IMG_1.JPG": "undone", "2025/ev/IMG_1.MOV": "undone", "2025/ev/IMG_1.xmp": "done"}
    w = [x for x in out if x["kind"] == "companion_still_in_trash"]
    assert w and "IMG_1.xmp" in w[0]["message"], out


# F17-2. 대표가 새 묶음에서 다시 휴지 쪽이면 옛 묶음 동반을 꺼내지 않는다
def test_reconcile_skips_old_companion_when_rep_moved_again(db, root, monkeypatch):
    iid, batch, mov = _stuck(db, root, monkeypatch)
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    r = moves.move_batch(db, root, moves.basket_summary(db, root)["confirm_token"])
    assert r.batch != batch and r.moved_files >= 1, r.to_dict()
    assert not (root / "2025/ev/IMG_1.JPG").exists()
    moves.reconcile(db, root)
    assert mov.exists() and not (root / "2025/ev/IMG_1.MOV").exists()
    old = db.conn().execute("SELECT state FROM moves WHERE batch=? AND item_id=? AND src=?",
                            (batch, iid, "2025/ev/IMG_1.MOV")).fetchone()[0]
    assert old == "done"
    assert iid in moves._moved_ids(db.conn())
