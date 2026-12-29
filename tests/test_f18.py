"""F18: G3 7차 — 사진만 Finder 로 원래 폴더가 아닌 곳에 꺼냈을 때, 휴지 쪽에 남은 동반(xmp·MOV)을 "비움"으로 숨기지 않는다."""
from __future__ import annotations

import os
import shutil

from phototidy import moves
from phototidy.scan import scan_into_db
from tests.conftest import touch
from tests.t2util import base_image, item_id, save

KIND = "companion_left_behind_rep_missing"


def _moved_with_xmp(db, root):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    touch(root / "2025/ev/IMG_1.MOV", b"m" * 300)
    touch(root / "2025/ev/IMG_1.JPG.xmp", b"<x:xmpmeta xmlns:x='adobe:ns:meta/'/>")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/ev/IMG_1.JPG")
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    r = moves.move_batch(db, root, moves.basket_summary(db, root)["confirm_token"])
    assert r.moved_files == 3, r.to_dict()
    jpg = [p for p in moves.trash_root(root).rglob("IMG_1.JPG")][0]
    os.makedirs(root / "2025/keep")
    shutil.move(str(jpg), str(root / "2025/keep/IMG_1.JPG"))         # 원래 폴더가 아닌 곳으로 꺼냄
    return iid, r.batch


def _states(db, iid):
    return [x[0] for x in db.conn().execute("SELECT state FROM moves WHERE item_id=? ORDER BY id", (iid,))]


def _left(root):
    return sorted(p.name for p in moves.trash_root(root).rglob("IMG_1*"))


def test_rep_taken_elsewhere_warns_not_emptied(db, root):
    iid, batch = _moved_with_xmp(db, root)
    for _ in range(2):                                                # 매번 경고, 스캔 뒤에도
        out = moves.reconcile(db, root)
        assert not any(x["kind"] == "emptied" for x in out), out
        w = [x for x in out if x["kind"] == KIND]
        assert len(w) == 1 and w[0]["level"] == "warn", out
        assert "IMG_1.MOV" in w[0]["message"] and "IMG_1.JPG.xmp" in w[0]["message"]
        assert "비우기 전에 사진 옆으로 옮기세요" in w[0]["message"]
        assert _states(db, iid) == ["done", "done", "done"]
        assert _left(root) == ["IMG_1.JPG.xmp", "IMG_1.MOV"]
        scan_into_db(db, root, ["2025"])


def test_undo_refusal_lists_left_companions(db, root):
    iid, batch = _moved_with_xmp(db, root)
    u = moves.undo_batch(db, root, batch)
    assert u.restored == 0
    w = [x for x in u.warnings if x.startswith("대표 사진이")]
    assert w and "아직 남은 파일" in w[0] and "IMG_1.MOV" in w[0] and "IMG_1.JPG.xmp" in w[0], u.warnings
    assert _states(db, iid) == ["done", "done", "done"]
    assert _left(root) == ["IMG_1.JPG.xmp", "IMG_1.MOV"]


def test_all_emptied_is_still_info(db, root):
    iid, batch = _moved_with_xmp(db, root)
    for p in list(moves.trash_root(root).rglob("IMG_1*")):
        os.unlink(p)                                                  # 캡틴이 정말 다 비움
    out = moves.reconcile(db, root)
    assert not any(x["kind"] == KIND for x in out)
    assert any(x["kind"] == "emptied" for x in out)
