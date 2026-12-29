"""F14: G3 3차 데이터 안전 리뷰 — 각 지적의 재현 테스트 (합성 이미지만)."""
from __future__ import annotations

import json
import os
import shutil

import numpy as np
import pytest

from phototidy import config, faces, moves
from phototidy.scan import scan_into_db
from phototidy.server import ApiError, App, Server
from tests.conftest import touch
from tests.t2util import base_image, item_id, save
from tests.test_server import Client


def _states(db, iid):
    return sorted(r[0] for r in db.conn().execute("SELECT state FROM moves WHERE item_id=?", (iid,)))


def _live_moved(db, root):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    touch(root / "2025/ev/IMG_1.MOV", b"m" * 300)
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/ev/IMG_1.JPG")
    assert db.conn().execute("SELECT COUNT(*) FROM companions WHERE item_id=?", (iid,)).fetchone()[0] == 1
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    b = moves.basket_summary(db, root)
    r = moves.move_batch(db, root, b["confirm_token"])
    assert r.moved_files == 2, r.to_dict()
    trash = moves.trash_root(root)
    mov = [p for p in trash.rglob("IMG_1.MOV")][0]
    jpg = [p for p in trash.rglob("IMG_1.JPG")][0]
    return iid, r.batch, jpg, mov


def _visible(db, root, iid):
    c = db.conn()
    assert iid not in moves._moved_ids(c)
    assert iid not in faces._moved_ids(c)
    assert not c.execute("SELECT 1 FROM moves WHERE item_id=? AND state IN ('intent','done')", (iid,)).fetchone()
    # 다시 버림 → 바구니에 들어온다
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    assert moves.basket_summary(db, root)["count"] == 1


# ================================================================ 1. 일부만 되돌린 묶음이 영구히 숨음


def test_undo_closes_companion_missing_in_trash(db, root):
    iid, batch, _, mov = _live_moved(db, root)
    os.unlink(mov)                                                     # 캡틴이 휴지 쪽 MOV 만 비움
    u = moves.undo_batch(db, root, batch)
    assert u.restored == 1
    assert (root / "2025/ev/IMG_1.JPG").exists()
    assert _states(db, iid) == ["undone", "undone"]
    assert any("동반 파일" in w for w in u.warnings)
    _visible(db, root, iid)


def test_reconcile_closes_companion_when_rep_restored_outside_app(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    os.unlink(mov)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))             # 앱 밖에서 사진만 되돌림
    out = moves.reconcile(db, root)
    assert _states(db, iid) == ["undone", "undone"]
    assert any(x["kind"] == "companion_left_behind" for x in out)
    assert not any(x["kind"] == "emptied" for x in out)
    _visible(db, root, iid)


def test_reconcile_repairs_old_stuck_companion_row(db, root):
    """예전 버전으로 대표만 되돌려져 동반 행이 done 으로 남은 DB 도 시작 때 고친다."""
    iid, batch, jpg, mov = _live_moved(db, root)
    os.unlink(mov)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))
    with db.transaction() as c:                                        # 옛 undo_batch 결과 재현
        c.execute("UPDATE moves SET state='undone' WHERE item_id=? AND src LIKE '%.JPG'", (iid,))
        c.execute("UPDATE decisions SET state='undecided' WHERE item_id=?", (iid,))
    assert iid in moves._moved_ids(db.conn())
    moves.reconcile(db, root)
    assert _states(db, iid) == ["undone", "undone"]
    _visible(db, root, iid)


def test_companion_really_emptied_with_rep_still_in_trash_stays_done(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    os.unlink(mov)                                                     # 사진은 아직 휴지 쪽 = 옮긴 상태 유지
    moves.reconcile(db, root)
    assert _states(db, iid) == ["done", "done"]


# ================================================================ 2. 분석 중 파일 이동 금지


class _BusyJob:
    def __init__(self, kind="analyze"):
        self.kind = kind

    def running(self):
        return True

    def snapshot(self):
        return {"kind": self.kind, "running": True, "step": "scan", "done": 0, "total": 0}

    def cancel(self):
        pass

    def join(self, timeout=None):
        pass


@pytest.fixture
def app(tmp_path, root):
    home = tmp_path / "home"
    home.mkdir()
    a = App(home=str(home))
    yield a
    a.job = None
    a.shutdown()


def test_move_undo_xmp_refused_while_analyzing_but_decide_ok(app, root):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    assert app.set_root(str(root), confirm=True)
    db = app.ensure_db()
    app.set_scope(["2025"])
    scan_into_db(db, app.root, ["2025"])
    iid = item_id(db, "2025/ev/IMG_1.JPG")
    real = app.job
    app.job = _BusyJob()
    assert app.decide([iid], "drop")["updated"] == 1                   # 결정은 분석 중에도 된다
    tok = moves.basket_summary(db, app.root)["confirm_token"]
    with pytest.raises(ApiError) as e:
        app.move(tok)
    assert e.value.status == 409 and e.value.code == "job_running"
    assert "옮길 수 있어요" in e.value.message
    with pytest.raises(ApiError) as e:
        app.undo_move("b1")
    assert e.value.code == "job_running"
    if app.faces_mod():
        with pytest.raises(ApiError) as e:
            app.xmp_write()
        assert e.value.code == "job_running" and "기록할 수 있어요" in e.value.message
    assert (root / "2025/ev/IMG_1.JPG").exists()
    app.job = _BusyJob("model")                                        # 모델 받기는 파일을 안 건드림 → 허용
    r = app.move(tok)
    assert r["moved"] == 1
    app.job = real


def test_http_xmp_undo_refused_while_analyzing(tmp_path, root):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    home = tmp_path / "home"
    home.mkdir()
    srv = Server(0, App(home=str(home)))
    srv.start_background()
    try:
        cl = Client(srv)
        st, d = cl.post("/api/root", {"path": str(root), "confirm": True})
        assert st == 200, d
        srv.app.ensure_db()
        real = srv.app.job
        srv.app.job = _BusyJob()
        for path, body in (("/api/xmp/undo", {"batch": "x"}), ("/api/xmp/write", {}),
                           ("/api/undo-move", {"batch": "x"}), ("/api/move", {"confirm_token": "t"})):
            st, d = cl.post(path, body)
            assert st == 409 and d["error"]["code"] == "job_running", (path, st, d)
        srv.app.job = real
    finally:
        srv.close()


def test_app_js_locks_buttons_while_analyzing():
    js = open(os.path.join(os.path.dirname(config.__file__), "web", "app.js"), encoding="utf-8").read()
    assert "function paintJobLocks" in js
    assert "분석이 끝난 뒤에 옮길 수 있어요" in js and "분석이 끝난 뒤에 기록할 수 있어요" in js
    html = open(os.path.join(os.path.dirname(config.__file__), "web", "index.html"), encoding="utf-8").read()
    assert 'id="moveWhy"' in html


# ================================================================ 3. 이어 붙일 때 확정 인물 보존


def _confirm_face(db, iid, box=(0.1, 0.1, 0.4, 0.4)):
    faces.ensure_tables(db)
    with db.transaction() as c:
        pid = c.execute("INSERT INTO persons(name) VALUES('엄마')").lastrowid
        fid = c.execute("INSERT INTO faces(item_id, box, det, emb, person_id, source, state, cluster) "
                        "VALUES(?,?,0.9,?,?,'manual','confirmed',NULL)",
                        (iid, json.dumps(list(box)), np.ones(512, dtype=np.float32).tobytes(), pid)).lastrowid
    return pid, fid


def test_rejoin_keeps_confirmed_person_as_suggestion(db, root):
    save(base_image(3), root / "2025/20250101_가족/IMG_1.JPG")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/20250101_가족/IMG_1.JPG")
    pid, fid = _confirm_face(db, iid)
    db.set_decision(iid, "keep")
    os.rename(root / "2025/20250101_가족", root / "2025/20250101_가족여행")   # 폴더 이름 변경
    s = scan_into_db(db, root, ["2025"])
    assert s.rejoined
    assert item_id(db, "2025/20250101_가족여행/IMG_1.JPG") == iid
    f = db.conn().execute("SELECT state, person_id, source FROM faces WHERE id=?", (fid,)).fetchone()
    assert (f["state"], f["person_id"]) == ("suggested", pid)
    assert f["source"] == config.FACE_SOURCE_CARRIED
    assert not db.conn().execute("SELECT 1 FROM decisions WHERE item_id=? AND state='keep'", (iid,)).fetchone()
    # 다음 제안 재계산(match_faces)에서도 지워지지 않고, 사람 탭에 제안으로 보인다
    faces.match_faces(db)
    assert db.conn().execute("SELECT state FROM faces WHERE id=?", (fid,)).fetchone()[0] == "suggested"
    ps = {p["id"]: p for p in faces.people_summary(db)["persons"]}
    assert ps[pid]["suggested"] == 1
    # xmp 쓰기 대상은 아님(다시 "맞음"을 눌러야 확정)
    assert iid not in faces._write_targets(db, None)
    faces.assign(db, [fid], pid)
    assert iid in faces._write_targets(db, None)


class _Engine:
    def __init__(self, boxes):
        self.boxes = boxes

    def detect(self, im):
        W, H = im.size
        return [([x0 * W, y0 * H, x1 * W, y1 * H], 0.95, np.ones(512, dtype=np.float32))
                for x0, y0, x1, y1 in self.boxes]


def test_redetect_carries_carried_suggestion_by_iou(db, root):
    save(base_image(4), root / "2025/a/IMG_1.JPG")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/a/IMG_1.JPG")
    pid, fid = _confirm_face(db, iid)
    os.rename(root / "2025/a", root / "2025/b")
    scan_into_db(db, root, ["2025"])
    from PIL import Image
    faces.detect_faces(db, root, [iid], _Engine([(0.11, 0.1, 0.41, 0.4), (0.6, 0.6, 0.9, 0.9)]),
                       image_for=lambda i, rel: Image.new("RGB", (400, 400)))
    rows = db.conn().execute("SELECT state, person_id, source FROM faces WHERE item_id=? ORDER BY id",
                             (iid,)).fetchall()
    got = sorted((r["state"], r["person_id"]) for r in rows)
    assert got == sorted([("suggested", pid), ("unknown", None)]), [tuple(r) for r in rows]
