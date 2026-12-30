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
    assert iid not in moves._moved_ids(db.conn())                      # F15: 대표가 원위치면 이미 숨지 않음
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


# ---------------------------------------------------------------- F15 (G2 리뷰 지적 수정)

def test_size_mismatch(db, root):
    """휴지 쪽 동반 파일이 있지만 크기만 다르면 행을 닫지 않는다(done 유지 + 경고) — 기록 없이 잃지 않게."""
    iid, batch, jpg, mov = _live_moved(db, root)
    with open(mov, "ab") as f:
        f.write(b"x")
    u = moves.undo_batch(db, root, batch)
    assert u.restored == 1
    assert mov.exists()
    assert _states(db, iid) == ["done", "undone"]
    assert any("휴지 쪽에 크기가 다른 파일이 남음" in w for w in u.warnings), u.warnings
    assert not any("동반 파일이 휴지 쪽에 없어" in w for w in u.warnings)
    moves.reconcile(db, root)                                          # 시작 때 정리에서도 닫히지 않는다
    assert _states(db, iid) == ["done", "undone"]


def test_close_left_behind_checks_existence_even_with_dsts(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    dst = db.conn().execute("SELECT dst FROM moves WHERE item_id=? AND dst LIKE '%.MOV'", (iid,)).fetchone()[0]
    w: list[str] = []
    with db.transaction() as tx:
        assert moves._close_left_behind(tx, str(root), iid, batch, 1, w, {dst}) == 0
    assert _states(db, iid) == ["done", "done"] and not w


def test_undo_refused_message_while_analyzing(app, root):
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    assert app.set_root(str(root), confirm=True)
    app.ensure_db()
    real = app.job
    app.job = _BusyJob()
    with pytest.raises(ApiError) as e:
        app.undo_move("b1")
    assert e.value.status == 409 and "분석이 끝난 뒤에 되돌릴 수 있어요" in e.value.message
    app.job = real


def test_reject_clears_carried_and_match_resets_source(db, root):
    save(base_image(3), root / "2025/a/IMG_1.JPG")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/a/IMG_1.JPG")
    pid, fid = _confirm_face(db, iid)
    os.rename(root / "2025/a", root / "2025/b")
    scan_into_db(db, root, ["2025"])
    assert db.conn().execute("SELECT source FROM faces WHERE id=?", (fid,)).fetchone()[0] == config.FACE_SOURCE_CARRIED
    faces.reject(db, [fid], pid)
    f = db.conn().execute("SELECT state, person_id, source FROM faces WHERE id=?", (fid,)).fetchone()
    assert (f["state"], f["person_id"], f["source"]) == ("unknown", None, "auto")
    # 어떤 경로로든 제안이 아닌데 carried 가 남았으면 제안 갱신 때 지운다(고정 제안 방지)
    with db.transaction() as c:
        c.execute("UPDATE faces SET source=? WHERE id=?", (config.FACE_SOURCE_CARRIED, fid))
    faces.match_faces(db)
    assert db.conn().execute("SELECT source FROM faces WHERE id=?", (fid,)).fetchone()[0] != config.FACE_SOURCE_CARRIED


def test_redetect_warns_when_carried_suggestion_lost(db, root, caplog):
    save(base_image(4), root / "2025/a/IMG_1.JPG")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/a/IMG_1.JPG")
    _confirm_face(db, iid)
    os.rename(root / "2025/a", root / "2025/b")
    scan_into_db(db, root, ["2025"])
    from PIL import Image
    import logging
    with caplog.at_level(logging.WARNING, logger="phototidy.faces"):
        faces.detect_faces(db, root, [iid], _Engine([(0.6, 0.6, 0.9, 0.9)]),
                           image_for=lambda i, rel: Image.new("RGB", (400, 400)))
    assert any("이어 붙임 인물 제안이 사라짐" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- G3 4차(지휘자 재현 test_g3r4 A·B·C)

def test_g3r4_A_size_mismatch_companion_kept_done(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    mov.write_bytes(b"m" * 301)
    u = moves.undo_batch(db, root, batch)
    assert mov.exists() and not (root / "2025/ev/IMG_1.MOV").exists()
    assert _states(db, iid) == ["done", "undone"]
    assert db.conn().execute("SELECT COUNT(*) FROM moves WHERE batch=? AND state='done'", (batch,)).fetchone()[0] == 1
    assert any("크기가 다른" in w for w in u.warnings)
    assert iid not in moves._moved_ids(db.conn())                      # 대표는 돌아왔으니 숨기지 않음


def test_g3r4_B_rep_back_companion_in_trash_auto_restored(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))             # Finder 로 사진만 원위치
    out = moves.reconcile(db, root)
    assert (root / "2025/ev/IMG_1.MOV").exists() and not mov.exists()  # 동반도 자동으로 원위치
    assert _states(db, iid) == ["undone", "undone"]
    assert any(x["kind"] == "restored_detected" for x in out)
    _visible(db, root, iid)


def test_g3r4_B2_companion_name_taken_gets_suffix(db, root):
    iid, batch, jpg, mov = _live_moved(db, root)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))
    touch(root / "2025/ev/IMG_1.MOV", b"other")                        # 같은 이름이 이미 있음
    moves.reconcile(db, root)
    assert (root / "2025/ev/IMG_1.MOV").read_bytes() == b"other"        # 덮어쓰지 않음
    assert not mov.exists()
    assert _states(db, iid) == ["undone", "undone"]


def test_g3r4_B3_restore_fails_warns_and_item_visible(db, root, monkeypatch):
    iid, batch, jpg, mov = _live_moved(db, root)
    shutil.move(str(jpg), str(root / "2025/ev/IMG_1.JPG"))

    def boom(a, b):
        raise OSError(1, "막힘")
    monkeypatch.setattr(moves, "_rename_excl", boom)
    out = moves.reconcile(db, root)
    w = [x for x in out if x["kind"] == "companion_still_in_trash"]
    assert w and w[0]["level"] == "warn" and "기록 탭에서 이 묶음 되돌리기" in w[0]["message"]
    assert mov.exists() and _states(db, iid) == ["done", "undone"]
    c = db.conn()
    assert iid not in moves._moved_ids(c) and iid not in faces._moved_ids(c)
    st = os.stat(root / "2025/ev/IMG_1.JPG")
    db.set_decision(iid, "drop", st.st_size, st.st_mtime_ns)
    assert moves.basket_summary(db, root)["count"] == 1


def test_g3r4_C_reject_then_match_not_sticky(db, root):
    save(base_image(3), root / "2025/a/IMG_1.JPG")
    scan_into_db(db, root, ["2025"])
    iid = item_id(db, "2025/a/IMG_1.JPG")
    pid, fid = _confirm_face(db, iid)
    os.rename(root / "2025/a", root / "2025/b")
    scan_into_db(db, root, ["2025"])
    faces.reject(db, [fid], pid)
    row = lambda: tuple(db.conn().execute("SELECT state,person_id,source FROM faces WHERE id=?", (fid,)).fetchone())
    assert row() == ("unknown", None, "auto")
    with db.transaction() as c:
        p2 = c.execute("INSERT INTO persons(name) VALUES(?)", ("B",)).lastrowid
        c.execute("INSERT INTO faces(item_id, box, det, emb, person_id, source, state, cluster) "
                  "VALUES(?,?,0.9,?,?,?,?,NULL)", (iid, "[0.6,0.6,0.9,0.9]", np.ones(512, dtype=np.float32).tobytes(),
                                                   p2, "manual", "confirmed"))
    faces.match_faces(db)
    assert row()[2] == "auto"
    with db.transaction() as c:
        c.execute("DELETE FROM faces WHERE person_id=? AND state=?", (p2, "confirmed"))
    faces.match_faces(db)
    assert row() == ("unknown", None, "auto")                          # 견본이 없어지면 제안도 풀린다(고정 안 됨)
