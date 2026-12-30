"""T10a 실제 HFS+ 볼륨 통합 시험에서 나온 버그의 재현 테스트.

- 하드를 분리하면 모든 API 가 500 "OperationalError: unable to open database file" 이었다 → 503 root_offline + 안내,
  /api/state 는 200 + offline 문구(화면 띠), 다시 연결하면 그대로 이어짐.
- 분석 도중 하드가 빠지면 원문 예외 대신 안내, 그리고 "파일 없음"으로 사진을 gone 처리하지 않는다.
- 묶음 전원 버림이면 확인창이 "2장 옮기기"였지만 실제로는 0장 → basket.group_blocked 로 버튼 장수를 맞춘다.
- 없는 루트(하드 미연결) 고르기 → "폴더가 아님" 대신 연결 확인 안내.
(분리는 루트 폴더 이름을 바꿔 흉내 낸다 — 실제 hdiutil detach 에서 같은 증상을 확인함.)
"""
from __future__ import annotations

import sqlite3

import pytest

from phototidy import jobs as jobs_mod
from tests.test_server import by_rel, client, rooted, server, wait_analyzed, wait_job  # noqa: F401 — 픽스처 재사용


def _analyzed(client):
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    assert client.post("/api/analyze", {})[0] == 200
    wait_analyzed(client)


def test_offline_root_gives_503_and_recovers(rooted, client):
    _analyzed(client)
    c = client.get("/api/candidates?reason=dup")[1]
    iid = c["items"][0]["id"]
    away = rooted.with_name(rooted.name + "-detached")
    rooted.rename(away)                                                 # 하드 분리 흉내
    try:
        st, s = client.get("/api/state")
        assert st == 200 and s["offline"] and "하드가 연결되어 있지 않습니다" in s["offline"]
        for path in ("/api/candidates", f"/api/groups/{c['items'][0]['group_id']}", "/api/basket",
                     "/api/history", f"/thumb/{iid}?s=320", f"/photo/{iid}", "/api/dirs?path=2025"):
            st, e = client.get(path)
            assert st == 503 and e["error"]["code"] == "root_offline", (path, st, e)
        for path, body in (("/api/decide", {"ids": [iid], "state": "drop"}), ("/api/analyze", {}),
                           ("/api/scope", {"include": ["2025"]})):
            st, e = client.post(path, body)
            assert st == 503 and e["error"]["code"] == "root_offline", (path, st, e)
    finally:
        away.rename(rooted)                                             # 다시 연결
    st, s = client.get("/api/state")
    assert st == 200 and s["offline"] is None and s["counts"]["items"] > 0
    assert client.get("/api/candidates?reason=dup")[0] == 200
    assert client.post("/api/decide", {"ids": [iid], "state": "drop"})[0] == 200


def test_root_missing_message(client, tmp_path):
    st, e = client.post("/api/root", {"path": str(tmp_path / "없는하드"), "confirm": True})
    assert st == 404 and "하드가 연결" in e["error"]["message"]


def test_basket_group_blocked_counts_refused(rooted, client):
    _analyzed(client)
    c = client.get("/api/candidates?reason=dup")[1]
    a = by_rel(c["items"], "2025/misc/a.jpg")
    ids = [m["id"] for m in client.get(f"/api/groups/{a['group_id']}")[1]["members"]]
    client.post("/api/decide", {"ids": ids, "state": "drop"})
    st, bk = client.get("/api/basket")
    if st == 503:
        pytest.skip("moves 없음")
    assert bk["count"] == 2 and bk["group_blocked"] == 2               # 화면 버튼: 옮길 사진 없음
    r = client.post("/api/move", {"confirm_token": bk["confirm_token"]})[1]
    assert r["moved"] == 0                                              # 실제로도 0장


def test_job_error_when_root_vanishes(rooted, client, server, monkeypatch):
    _analyzed(client)
    job = server.app.job
    away = rooted.with_name(rooted.name + "-detached")

    def boom(steps):
        rooted.rename(away)
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(job, "_analyze", boom)
    try:
        job._run_analyze(["scan"])
        assert "하드가 분리" in job.snapshot()["error"]
    finally:
        away.rename(rooted)


def test_file_not_found_with_root_gone_does_not_mark_gone(rooted, client, server, monkeypatch):
    _analyzed(client)
    job = server.app.job
    db = server.app.db
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM items WHERE gone=0")]
    marked = []
    monkeypatch.setattr(job, "_mark_missing", lambda i: marked.append(i))

    def missing(*a, **k):
        raise FileNotFoundError("x")
    import phototidy.meta as meta
    monkeypatch.setattr(meta, "run_meta", missing)
    away = rooted.with_name(rooted.name + "-detached")
    rooted.rename(away)
    try:
        with pytest.raises(FileNotFoundError):
            job._run_step("meta", ids, lambda d, t: None)
        assert marked == []
    finally:
        away.rename(rooted)
    job._run_step("meta", ids, lambda d, t: None)                       # 하드가 있으면 기존대로 누락 표시
    assert marked == [ids]
    assert jobs_mod.STEPS[0] == "scan"
