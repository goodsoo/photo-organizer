"""F12: G3 데이터 안전 지적 — 각 지적의 재현 테스트 (합성 이미지만)."""
from __future__ import annotations

import json
import os
import time

import pytest

from phototidy import candidates, config, faces, meta, moves, xmp
from phototidy.common import mark_step
from phototidy.jobs import JobRunner
from phototidy.scan import nfc, scan_into_db
from phototidy.server import App, Server
from tests.conftest import XMP_OSXPHOTOS, touch
from tests.t2util import base_image, item_id, pipeline, reasons_of, save

XMP_NO_RATING = XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", "")


def live_rows(db):
    c = db.conn()
    comp = sorted((r["rel"], r["role"]) for r in c.execute("SELECT rel, role FROM companions"))
    items = sorted(r["rel"] for r in c.execute("SELECT rel FROM items WHERE gone=0"))
    return comp, items


def set_cid(db, rel, cid="CID-1"):
    """meta 가 ContentIdentifier 를 읽은 것처럼 — 합성 JPG 엔 ID 가 없어서 DB 에 직접."""
    iid = item_id(db, rel)
    with db.transaction() as c:
        c.execute("UPDATE items SET content_id=? WHERE id=?", (cid, iid))
        mark_step(c, iid, config.STEP_META)


def make_live(root, folder="2025/ev"):
    save(base_image(1), root / folder / "IMG_1.JPG")
    touch(root / folder / "IMG_1.MOV", b"m" * 200)


# ================================================================ 1. 두 번째 분석부터 라이브 짝 풀림


def run_scan(db, root, scope):
    j = JobRunner(db, root, lambda: scope, app_root=root)
    assert j.start(["scan"])
    j.join(60)
    s = j.snapshot()
    assert not s["running"] and not s.get("error"), s


def test_jobs_rescan_keeps_live_pair_after_meta_id(db, root):
    make_live(root)
    run_scan(db, root, ["2025"])
    assert live_rows(db) == ([("2025/ev/IMG_1.MOV", "live")], ["2025/ev/IMG_1.JPG"])
    set_cid(db, "2025/ev/IMG_1.JPG")                                   # 1차 meta: 사진에만 ID
    run_scan(db, root, ["2025"])                                       # 2차 분석(jobs 경로)
    assert live_rows(db) == ([("2025/ev/IMG_1.MOV", "live")], ["2025/ev/IMG_1.JPG"])
    run_scan(db, root, ["2025"])                                       # 3차도
    assert live_rows(db) == ([("2025/ev/IMG_1.MOV", "live")], ["2025/ev/IMG_1.JPG"])


def test_content_id_map_inherits_live_companion(db, root):
    make_live(root)
    scan_into_db(db, str(root), ["2025"])
    set_cid(db, "2025/ev/IMG_1.JPG")
    m = meta.content_id_map(db)
    assert m["2025/ev/IMG_1.JPG"] == "CID-1" and m["2025/ev/IMG_1.MOV"] == "CID-1"
    scan_into_db(db, str(root), ["2025"], content_ids=m)               # 옛 호출 형태로도 짝 유지
    assert live_rows(db)[0] == [("2025/ev/IMG_1.MOV", "live")]


def test_standalone_mov_meta_read_without_id_not_paired(db, root):
    """MOV 가 독립 항목으로 메타를 읽었는데 ID 가 없고 사진엔 ID → 짝 안 함(ID 규칙 유지)."""
    save(base_image(1), root / "2025/ev/IMG_1.JPG")
    touch(root / "2025/ev/IMG_1 (1).MOV", b"m")                        # (1) 접미 — 1차엔 독립
    scan_into_db(db, str(root), ["2025"])
    os.rename(root / "2025/ev/IMG_1 (1).MOV", root / "2025/ev/IMG_1.MOV")
    scan_into_db(db, str(root), ["2025"])                              # 이어 붙음(같은 지문) → 아직 meta 전
    # 두 항목이 따로이면(이어 붙어 독립 video) 메타 읽음 표시
    rows = {r["rel"]: r["id"] for r in db.conn().execute("SELECT id, rel FROM items WHERE gone=0")}
    if "2025/ev/IMG_1.MOV" in rows:
        with db.transaction() as c:
            mark_step(c, rows["2025/ev/IMG_1.MOV"], config.STEP_META)
        set_cid(db, "2025/ev/IMG_1.JPG")
        scan_into_db(db, str(root), ["2025"])
        assert "2025/ev/IMG_1.MOV" in live_rows(db)[1]
    else:                                                              # stem 규칙으로 이미 짝 — 그 뒤 ID 생겨도 유지
        set_cid(db, "2025/ev/IMG_1.JPG")
        scan_into_db(db, str(root), ["2025"])
        assert live_rows(db)[0] == [("2025/ev/IMG_1.MOV", "live")]


def wait_job(app, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if app.job is None or not app.job.running():
            return
        time.sleep(0.1)
    raise AssertionError("job timeout")


@pytest.fixture
def app(tmp_path, root):
    home = tmp_path / "home"
    home.mkdir()
    a = App(home=str(home))
    yield a
    a.shutdown()


def test_server_analyze_twice_keeps_live_pair(tmp_path, root):
    """서버 '분석' 2회(실제 meta·thumbs·quality 포함) — 사이에 사진이 ID 를 얻어도 MOV 는 라이브 동반."""
    import http.client
    make_live(root)
    save(base_image(2), root / "2025/ev/other.jpg")
    home = tmp_path / "home"
    home.mkdir()
    srv = Server(0, App(home=str(home)))
    srv.start_background()
    try:
        def post(path, body):
            c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
            c.request("POST", path, body=json.dumps(body).encode(),
                      headers={"Host": f"127.0.0.1:{srv.port}", "X-Token": srv.app.token,
                               "Content-Type": "application/json"})
            r = c.getresponse()
            d = json.loads(r.read())
            c.close()
            return r.status, d
        assert post("/api/root", {"path": str(root), "confirm": True})[0] == 200
        assert post("/api/scope", {"include": ["2025"]})[0] == 200
        assert post("/api/analyze", {})[0] == 200
        wait_job(srv.app)
        db = srv.app.ensure_db()
        assert live_rows(db) == ([("2025/ev/IMG_1.MOV", "live")], ["2025/ev/IMG_1.JPG", "2025/ev/other.jpg"])
        with db.transaction() as c:                                    # meta 가 ID 를 읽은 것처럼
            c.execute("UPDATE items SET content_id='CID-1' WHERE rel='2025/ev/IMG_1.JPG'")
        assert post("/api/analyze", {})[0] == 200
        wait_job(srv.app)
        assert srv.app.job.snapshot().get("error") is None
        assert live_rows(db) == ([("2025/ev/IMG_1.MOV", "live")], ["2025/ev/IMG_1.JPG", "2025/ev/other.jpg"])
    finally:
        srv.close()


# ================================================================ 2. 라이브 MOV — "이 사본에만"·일괄 제외


def put_same(root, rels, seed=1):
    first = root / rels[0]
    save(base_image(seed), first)
    for rel in rels[1:]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(first.read_bytes())


def test_live_only_here_and_not_sure(db, root):
    put_same(root, ["2025/20250301_trip/IMG_1.JPG", "2025/misc/IMG_1.JPG"])
    touch(root / "2025/misc/IMG_1.MOV", b"live")                       # 라이브는 misc 쪽에만
    pipeline(db, root, ["2025"])
    with db.transaction() as c:                                        # 라이브 없는 쪽을 대표로(★)
        c.execute("UPDATE items SET rating=3 WHERE rel='2025/20250301_trip/IMG_1.JPG'")
    candidates.rebuild_groups_and_reasons(db, ["2025"], root)
    rr = reasons_of(db, "2025/misc/IMG_1.JPG")["dup"]
    d = json.loads(rr["detail"])
    assert d.get("info_only_here") == 1 and d["only"] == ["live"]
    assert not candidates.is_sure(db, rr["item_id"], "dup", rr["score"], d)
    sure = db.conn().execute("SELECT " + candidates._SURE_SQL + " FROM reasons r JOIN items i ON i.id=r.item_id "
                             "WHERE r.item_id=? AND r.reason='dup'", (rr["item_id"],)).fetchone()[0]
    assert sure == 0


def test_bulk_allowed_when_both_live_and_blocked_when_one_live(app, root):
    put_same(root, ["2025/20250301_trip/IMG_1.JPG", "2025/misc/IMG_1.JPG"])
    touch(root / "2025/20250301_trip/IMG_1.MOV", b"l1")
    touch(root / "2025/misc/IMG_1.MOV", b"l2")
    assert app.set_root(str(root), confirm=True)
    db = app.ensure_db()
    app.set_scope(["2025"])
    pipeline(db, app.root, ["2025"])
    cand = item_id(db, "2025/misc/IMG_1.JPG")
    det = json.loads(reasons_of(db, "2025/misc/IMG_1.JPG")["dup"]["detail"])
    assert not det.get("info_only_here")
    assert not app._no_bulk(cand, det, "dup")                          # F13: 둘 다 라이브면 잃는 게 없다
    sure = db.conn().execute("SELECT " + candidates._SURE_SQL + " FROM reasons r JOIN items i ON i.id=r.item_id "
                             "WHERE r.item_id=? AND r.reason='dup'", (cand,)).fetchone()[0]
    assert sure == 1
    r = app.decide([cand], "drop", bulk=True)
    assert r["ids"] == [cand]


def test_bulk_blocked_when_only_one_has_live_or_raw(app, root):
    put_same(root, ["2025/20250301_trip/IMG_1.JPG", "2025/misc/IMG_1.JPG"])
    touch(root / "2025/misc/IMG_1.MOV", b"l2")                         # 라이브는 후보 쪽에만
    put_same(root, ["2025/20250302_x/B.JPG", "2025/misc2/B.JPG"], seed=5)
    touch(root / "2025/misc2/B.CR2", b"raw")                           # RAW 도 후보 쪽에만
    assert app.set_root(str(root), confirm=True)
    db = app.ensure_db()
    app.set_scope(["2025"])
    pipeline(db, app.root, ["2025"])
    with db.transaction() as c:
        c.execute("UPDATE items SET rating=3 WHERE rel IN ('2025/20250301_trip/IMG_1.JPG','2025/20250302_x/B.JPG')")
    candidates.rebuild_groups_and_reasons(db, ["2025"], app.root)
    for rel in ("2025/misc/IMG_1.JPG", "2025/misc2/B.JPG"):
        cand = item_id(db, rel)
        det = json.loads(reasons_of(db, rel)["dup"]["detail"])
        assert det.get("info_only_here") == 1, rel
        assert app._no_bulk(cand, det, "dup")
        r = app.decide([cand], "drop", bulk=True)
        assert r["ids"] == [] and r["skipped"] == [cand]
        assert app.decide([cand], "drop")["ids"] == [cand]             # 하나씩은 된다


def test_basket_live_only_here(db, root):
    put_same(root, ["2025/20250301_trip/IMG_1.JPG", "2025/misc/IMG_1.JPG"])
    touch(root / "2025/misc/IMG_1.MOV", b"live")
    pipeline(db, root, ["2025"])
    livec = item_id(db, "2025/misc/IMG_1.JPG")
    st = os.stat(root / "2025/misc/IMG_1.JPG")
    db.set_decision(livec, "drop", st.st_size, st.st_mtime_ns)
    assert moves.basket_summary(db, root)["info_only_here_count"] == 1
    # 라이브 없는 쪽을 버리면 표시 없음
    db.set_decision(livec, "undecided")
    other = item_id(db, "2025/20250301_trip/IMG_1.JPG")
    st = os.stat(root / "2025/20250301_trip/IMG_1.JPG")
    db.set_decision(other, "drop", st.st_size, st.st_mtime_ns)
    assert moves.basket_summary(db, root)["info_only_here_count"] == 0


# ================================================================ 3. xmp 되돌리기 판정 강화


def _write(photo, root, batch, name="새사람"):
    plan = xmp.plan_write(photo, [name], [xmp.Region(name=name, x=0.1, y=0.1, w=0.1, h=0.1, type="Face")],
                          1, dims=(64, 64))
    wr = xmp.apply_write(plan, faces.backup_dir(root, batch), root=root)
    assert wr.ok, wr.error
    return wr


def _batch(db, recs, batch="xb"):
    faces.ensure_tables(db)
    with db.transaction() as c:
        c.execute("INSERT INTO xmp_batches(batch, at, state) VALUES(?, 0, 'done')", (batch,))
        for i, rec in enumerate(recs, 1):
            c.execute("INSERT INTO xmp_writes(batch, item_id, path, added, created) VALUES(?,?,?,?,?)",
                      (batch, i, rec["path"], json.dumps(rec, ensure_ascii=False), 1 if rec.get("created") else 0))


def test_write_records_sha_and_mtime(root):
    save(base_image(1), root / "2025/a.jpg")
    wr = _write(root / "2025/a.jpg", root, "xb")
    d = wr.to_dict()
    assert d["sha256"] == xmp.file_sha256(wr.path) and d["mtime_ns"] == os.stat(wr.path).st_mtime_ns


def test_undo_keeps_rel_path_and_exact_retry(db, root):
    save(base_image(1), root / "2025/a.jpg")
    save(base_image(2), root / "2026/a.jpg")                            # 다른 폴더, 같은 이름
    w1, w2 = _write(root / "2025/a.jpg", root, "xb"), _write(root / "2026/a.jpg", root, "xb")
    _batch(db, [w1.to_dict(), w2.to_dict()])
    trash = faces.backup_dir(root, "xb") / "undone"
    u = faces.xmp_undo_batch(db, root, "xb")
    assert u["undone"] == 2 and not u["failed"]
    assert (trash / "2025/a.jpg.xmp").is_file() and (trash / "2026/a.jpg.xmp").is_file()
    recs = [json.loads(r[0]) for r in db.conn().execute("SELECT added FROM xmp_writes ORDER BY id")]
    assert recs[0]["trashed_to"] == str(trash / "2025/a.jpg.xmp")


def test_retry_does_not_count_same_name_from_other_folder(db, root):
    save(base_image(1), root / "2025/a.jpg")
    save(base_image(2), root / "2026/a.jpg")
    w1, w2 = _write(root / "2025/a.jpg", root, "xb"), _write(root / "2026/a.jpg", root, "xb")
    trash = faces.backup_dir(root, "xb") / "undone"
    # 2026 쪽 사이드카만 undone/ 에 옮겨져 있고, 2025 쪽 사이드카는 (사진이 옮겨져) 사라진 상태
    assert xmp.undo_write(w2.to_dict(), trash, root=root).action == "moved_to_trash"
    os.rename(w1.path, root / "elsewhere.xmp")
    _batch(db, [w1.to_dict(), w2.to_dict()])
    u = faces.xmp_undo_batch(db, root, "xb")
    assert u["undone"] == 1                                            # 2026 = 정확한 자리 → 성공
    assert [f["path"] for f in u["failed"]] == [str(w1.path)] and u["failed"][0]["missing"]
    # 옛 방식(파일명만)이라면 undone/a.jpg.xmp 를 2025 쪽 것으로 오인했을 자리
    assert not (trash / "a.jpg.xmp").exists()


def test_undo_fails_when_sidecar_changed_after_write(db, root):
    save(base_image(1), root / "2025/a.jpg")
    (root / "2025/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")
    wr = _write(root / "2025/a.jpg", root, "xb")
    _batch(db, [wr.to_dict()])
    # 다른 앱이 사이드카를 고침(키워드 추가 흉내 — 내용만 바뀜)
    txt = wr.path.read_text("utf-8").replace("</x:xmpmeta>", "<!-- edited --></x:xmpmeta>")
    wr.path.write_text(txt, "utf-8")
    u = faces.xmp_undo_batch(db, root, "xb")
    assert u["undone"] == 0 and len(u["failed"]) == 1 and u["failed"][0]["changed"]
    assert "새사람" in xmp.read_xmp(wr.path).persons                     # 값을 빼지 않음
    assert db.conn().execute("SELECT state FROM xmp_batches WHERE batch='xb'").fetchone()[0] == "undo-partial"


def _confirm_face(db, iid, name, box=(0.1, 0.1, 0.2, 0.2)):
    faces.ensure_tables(db)
    with db.transaction() as c:
        pid = c.execute("INSERT INTO persons(name) VALUES(?)", (name,)).lastrowid
        fid = c.execute("INSERT INTO faces(item_id, box, person_id, state, source) VALUES(?,?,?,?,?)",
                        (iid, json.dumps(list(box)), pid, "confirmed", "manual")).lastrowid
        c.execute("INSERT INTO face_meta(face_id, via) VALUES(?, 'cluster')", (fid,))


def test_two_batches_same_sidecar_undo_any_order(db, root):
    """우리 앱이 같은 사이드카에 두 번 쓴 건 '바뀜' 이 아님 — 어느 순서로 되돌려도 된다(기대 sha 를 이어 받음)."""
    save(base_image(1), root / "2025/a.jpg")
    scan_into_db(db, str(root), ["2025"])
    iid = item_id(db, "2025/a.jpg")
    try:
        _confirm_face(db, iid, "가")
    except Exception as e:                                             # noqa: BLE001
        pytest.skip(f"faces 스키마가 달라 생략: {e}")
    b1 = faces.xmp_write_batch(db, root, ["2025"])
    assert b1["written"] == 1, b1
    _confirm_face(db, iid, "나", box=(0.6, 0.6, 0.8, 0.8))
    b2 = faces.xmp_write_batch(db, root, ["2025"])
    assert b2["written"] == 1, b2
    u1 = faces.xmp_undo_batch(db, root, b1["batch"])                   # 먼저 쓴 것부터
    assert u1["undone"] == 1 and not u1["failed"], u1
    u2 = faces.xmp_undo_batch(db, root, b2["batch"])
    assert u2["undone"] == 1 and not u2["failed"], u2


# ================================================================ 4. 사진 없는 항목엔 xmp 안 씀


def test_write_batch_skips_missing_photo(db, root):
    save(base_image(1), root / "2025/a.jpg")
    scan_into_db(db, str(root), ["2025"])
    iid = item_id(db, "2025/a.jpg")
    try:
        _confirm_face(db, iid, "가")
    except Exception as e:                                             # noqa: BLE001
        pytest.skip(f"faces 스키마가 달라 생략: {e}")
    os.rename(root / "2025/a.jpg", root / "a-moved.jpg")              # 스캔 전 사진이 사라짐
    res = faces.xmp_write_batch(db, root, ["2025"])
    assert res["written"] == 0 and res["errors"][0]["missing_photo"]
    assert not (root / "2025/a.jpg.xmp").exists() and not (root / "2025/a.xmp").exists()


# ================================================================ 5. 흡수된 옛 항목 결정은 1회만


def test_absorbed_decision_applied_once(db, root):
    save(base_image(3), root / "2025/IMG_0007.JPG")
    save(base_image(4), root / "2025/IMG_E0007.JPG")
    scan_into_db(db, str(root), ["2025"])
    orig = item_id(db, "2025/IMG_0007.JPG")
    st = os.stat(root / "2025/IMG_E0007.JPG")
    now = int(time.time())
    with db.transaction() as c:
        edit_id = c.execute("INSERT INTO items(rel, rel_nfc, folder, size, mtime, qhash, ext, kind, first_seen, "
                            "last_seen) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            ("2025/IMG_E0007.JPG", nfc("2025/IMG_E0007.JPG"), "2025", st.st_size, st.st_mtime_ns,
                             "q", ".jpg", "photo", now, now)).lastrowid
    db.set_decision(edit_id, "keep")
    so = os.stat(root / "2025/IMG_0007.JPG")
    db.set_decision(orig, "drop", so.st_size, so.st_mtime_ns)
    s1 = scan_into_db(db, str(root), ["2025"])
    assert db.get_decision(orig) == "undecided" and any("미결정" in w for w in s1.warnings)
    assert db.get_decision(edit_id) == "undecided"                    # 옛 항목 결정 정리됨
    db.set_decision(orig, "drop", so.st_size, so.st_mtime_ns)          # 캡틴이 다시 확인하고 버림
    s2 = scan_into_db(db, str(root), ["2025"])                         # 재스캔
    assert db.get_decision(orig) == "drop"
    assert not any("미결정" in w for w in s2.warnings)
