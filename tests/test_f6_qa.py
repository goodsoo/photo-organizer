"""F6: 처음 쓰는 사람 QA 지적(autopilot QA-report.md H1~H3 · M1 · M2 · M4) 재현 테스트."""
from __future__ import annotations

import os

import pytest

from phototidy import config, preflight
from tests.test_server import by_rel, client, make_tree, rooted, server, wait_analyzed, wait_job  # noqa: F401 — 픽스처 재사용


def _org(p) -> str:
    return os.path.join(os.path.realpath(p), config.ORGANIZER_DIRNAME)


def _analyzed(client):
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    assert client.post("/api/analyze", {})[0] == 200
    return wait_analyzed(client)


# ---------------------------------------------------------------- H1


def test_pick_root_does_not_create_organizer_until_analyze(rooted, client):
    assert not os.path.exists(_org(rooted))                             # 루트 고르기만으로는 흔적 없음
    st, s = client.get("/api/state")
    assert s["has_db"] is False and s["analyzed"] is False and s["preflight"]["writable"] is True
    assert client.get("/api/dirs?path=")[0] == 200                       # 범위 고르기도 DB 없이
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    assert not os.path.exists(_org(rooted))
    st, c = client.get("/api/candidates")
    assert st == 200 and c["items"] == [] and all(r["count"] == 0 for r in c["reasons"])
    assert client.get("/api/history")[1]["moves"] == []
    assert not os.path.exists(_org(rooted))
    # 분석 시작 때 _organizer(DB·LOCK) 생성, 범위도 DB 에 저장
    s = _analyzed(client)
    assert os.path.isfile(os.path.join(_org(rooted), config.DB_FILENAME))
    assert preflight.read_lock(os.path.realpath(rooted))["pid"] == os.getpid()
    assert s["has_db"] and s["analyzed"] and s["job"]["finished"] is True
    assert s["scope"] == ["2025"]


def test_repick_root_releases_old_lock(rooted, client, tmp_path):
    _analyzed(client)
    assert preflight.read_lock(os.path.realpath(rooted)) is not None
    other = tmp_path / "다른하드"
    (other / "x").mkdir(parents=True)
    st, d = client.post("/api/root", {"path": str(other), "confirm": True})
    assert st == 200, d
    assert preflight.read_lock(os.path.realpath(rooted)) is None         # 옛 루트 LOCK 해제
    assert not os.path.exists(_org(other))
    st, s = client.get("/api/state")
    assert s["root"] == os.path.realpath(other) and s["scope"] == [] and s["has_db"] is False
    # 전에 분석한 루트로 돌아오면 열 때 바로 LOCK + 범위 복원
    st, d = client.post("/api/root", {"path": str(rooted), "confirm": True})
    assert st == 200, d
    assert preflight.read_lock(os.path.realpath(rooted))["pid"] == os.getpid()
    st, s = client.get("/api/state")
    assert s["has_db"] and s["analyzed"] and s["scope"] == ["2025"]


def test_repick_refused_while_analyzing(rooted, client, server, tmp_path, monkeypatch):
    other = tmp_path / "다른"
    other.mkdir()
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    server.app.ensure_db()
    monkeypatch.setattr(server.app.job, "running", lambda: True)
    st, e = client.post("/api/root", {"path": str(other), "confirm": True})
    assert st == 409 and e["error"]["code"] == "job_running"


def test_dirs_absolute_browse_after_root(rooted, client):
    st, d = client.get("/api/dirs?path=/Volumes")                         # 다른 폴더 열기: 루트를 고른 뒤에도 /Volumes
    assert st == 200 and d["path"] == "/Volumes"
    assert client.get("/api/dirs?path=/etc")[0] == 400


def test_nested_warning_only_for_real_records(tmp_path, client):
    top = tmp_path / "하드"
    child = top / "사진"
    make_tree(child)
    (top / config.ORGANIZER_DIRNAME).mkdir()                              # 예전에 열어보기만 한 흔적(DB 없음)
    st, d = client.post("/api/root", {"path": str(child), "confirm": True})
    assert st == 200
    assert not any("상위" in w["text"] for w in d["preflight"]["warnings"])


def test_low_free_space_warns_not_blocks(rooted, client, monkeypatch):
    import shutil
    from collections import namedtuple
    U = namedtuple("U", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: U(10, 10, 143 * 1024 ** 2))
    st, d = client.post("/api/root", {"path": str(rooted), "confirm": True})
    assert st == 200
    ws = d["preflight"]["warnings"]
    assert not [w for w in ws if w["level"] == "block"] and any("썸네일" in w["text"] for w in ws)
    assert d["preflight"]["writable"] is True
    monkeypatch.setattr(shutil, "disk_usage", lambda p: U(10, 10, 20 * 1024 ** 2))
    st, d = client.post("/api/root", {"path": str(rooted), "confirm": True})
    assert any(w["level"] == "block" for w in d["preflight"]["warnings"]) and d["preflight"]["writable"] is False
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    st, e = client.post("/api/analyze", {})
    assert st == 409 and not os.path.exists(_org(rooted))


# ---------------------------------------------------------------- H2 · H3


def _drop_dup(client):
    c = client.get("/api/candidates?reason=dup")[1]
    a = by_rel(c["items"], "2025/misc/a.jpg")
    assert client.post("/api/decide", {"ids": [a["id"]], "state": "drop"})[1]["ids"] == [a["id"]]
    return a


def test_move_missing_file_marked_gone_with_reason(rooted, client):
    _analyzed(client)
    a = _drop_dup(client)
    blur = client.get("/api/candidates?reason=blurry")[1]["items"][0]
    client.post("/api/decide", {"ids": [blur["id"]], "state": "drop"})
    st, bk = client.get("/api/basket")
    if st == 503:
        pytest.skip("moves 없음")
    os.unlink(os.path.join(rooted, a["rel"]))                            # 밖에서 지움
    r = client.post("/api/move", {"confirm_token": bk["confirm_token"]})[1]
    assert r["moved"] == 1
    g = r["skip_groups"]
    assert g == [{"reason": "missing", "text": "파일 없음", "count": 1, "names": ["a.jpg"], "more": 0}]
    # 사라진 사진은 바구니·후보에서 빠진다 → 다시 옮겨도 "건너뜀" 반복 없음
    bk = client.get("/api/basket")[1]
    assert bk["count"] == 0
    c = client.get("/api/candidates?reason=dup")[1]
    assert all(i["id"] != a["id"] for i in c["items"])


def test_skip_groups_caps_names():
    from phototidy.server import skip_groups
    sk = [{"item_id": i, "rel": f"d/{i}.jpg", "reason": "missing"} for i in range(25)]
    sk.append({"item_id": 99, "rel": "x/z.jpg", "reason": "changed"})
    g = skip_groups(sk)
    assert g[0]["count"] == 25 and len(g[0]["names"]) == config.MOVE_SKIP_SHOW and g[0]["more"] == 5
    assert g[1]["names"] == [] and g[1]["more"] == 1


def test_basket_preview_and_reason_counts(rooted, client):
    _analyzed(client)
    a = _drop_dup(client)
    blur = client.get("/api/candidates?reason=blurry")[1]["items"][0]
    client.post("/api/decide", {"ids": [blur["id"]], "state": "drop"})
    st, bk = client.get("/api/basket")
    if st == 503:
        pytest.skip("moves 없음")
    assert {p["id"] for p in bk["preview"]} == {a["id"], blur["id"]}
    assert all(p["thumb"].startswith("/thumb/") for p in bk["preview"])
    assert bk["reason_counts"]["dup"] == 1 and bk["reason_counts"]["blurry"] >= 1


def test_history_move_lists_files(rooted, client):
    _analyzed(client)
    a = _drop_dup(client)
    st, bk = client.get("/api/basket")
    if st == 503:
        pytest.skip("moves 없음")
    r = client.post("/api/move", {"confirm_token": bk["confirm_token"]})[1]
    st, h = client.get(f"/api/history/move/{r['batch']}")
    assert st == 200 and [x["rel"] for x in h["items"]] == [a["rel"]] and h["items"][0]["state"] == "done"
    assert client.get("/api/history/move/nope")[0] == 404


# ---------------------------------------------------------------- M1 · M2 · M4


def test_item_detail_for_loupe(rooted, client):
    _analyzed(client)
    c = client.get("/api/candidates?reason=dup")[1]
    it = c["items"][0]
    st, d = client.get(f"/api/items/{it['id']}")
    assert st == 200 and d["rel"] == it["rel"] and d["w"] and d["h"] and d["size"]
    assert set(d["xmp"]) >= {"named", "gps", "keywords", "any"}
    assert client.get("/api/items/999999")[0] == 404


def test_state_recovers_after_reconnect(rooted, client):
    _analyzed(client)
    away = rooted.with_name(rooted.name + "-detached")
    rooted.rename(away)
    try:
        assert client.get("/api/state")[1]["offline"]
    finally:
        away.rename(rooted)
    st, s = client.get("/api/state")                                     # 다음 폴링에서 바로 해제
    assert st == 200 and s["offline"] is None


def test_empty_analysis_marks_analyzed(server, client, root):
    (root / "빈").mkdir(parents=True)
    assert client.post("/api/root", {"path": str(root), "confirm": True})[0] == 200
    assert client.post("/api/scope", {"include": ["빈"]})[0] == 200
    assert client.post("/api/analyze", {})[0] == 200
    s = wait_job(client)
    assert s["analyzed"] is True and s["counts"]["items"] == 0 and s["job"]["finished"] is True
