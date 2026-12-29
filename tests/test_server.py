"""T6 서버: 토큰·Host·Origin·경로 거부(P8), /api/dirs, LOCK(P9), root→scope→analyze→후보→결정→바구니→이동→기록→되돌리기."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from phototidy import config
from phototidy.server import App, Server
from tests.conftest import XMP_OSXPHOTOS
from tests.t2util import base_image, blurred, save

XMP_INFO = XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", "")      # 인물·키워드 있음, ★ 없음
REPO = Path(__file__).resolve().parent.parent


def put_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())


def make_tree(root: Path) -> None:
    y = root / "2025"
    save(base_image(1), y / "20250301_trip" / "a.jpg")                 # 대표(정리 폴더)
    put_copy(y / "20250301_trip" / "a.jpg", y / "misc" / "a.jpg")       # 완전중복 후보
    save(base_image(2), y / "20250301_trip" / "b.jpg")                 # 둘 다 인물 정보 → 후보도 no_bulk
    put_copy(y / "20250301_trip" / "b.jpg", y / "misc" / "b.jpg")
    (y / "20250301_trip" / "b.jpg.xmp").write_text(XMP_INFO, "utf-8")
    (y / "misc" / "b.jpg.xmp").write_text(XMP_INFO, "utf-8")
    save(blurred(base_image(3)), y / "misc" / "blur.jpg")
    save(base_image(4), y / "misc" / "plain.jpg")
    save(base_image(5), root / "2024" / "other.jpg")                   # 범위 밖


class Client:
    def __init__(self, srv: Server, token: str | None = "ok"):
        self.port = srv.port
        self.token = srv.app.token if token == "ok" else token

    def req(self, method, path, body=None, host=None, origin=None, token="default"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        tok = self.token if token == "default" else token
        if tok is not None:
            h["X-Token"] = tok
        if origin:
            h["Origin"] = origin
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        ct = r.getheader("Content-Type") or ""
        return r.status, (json.loads(raw) if "json" in ct else raw)

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.req("POST", path, body if body is not None else {}, **kw)


@pytest.fixture
def server(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    srv = Server(0, App(home=str(home)))
    srv.start_background()
    yield srv
    srv.close()


@pytest.fixture
def client(server):
    return Client(server)


@pytest.fixture
def rooted(server, client, root):
    make_tree(root)
    st, d = client.post("/api/root", {"path": str(root), "confirm": True})
    assert st == 200, d
    return root


# ---------------------------------------------------------------- P8 보안


def test_static_without_token_but_api_needs_token(server, client):
    st, body = client.get("/", token=None)
    assert st == 200 and b"<html" in body
    st, _ = client.get("/app.js", token=None)
    assert st == 200
    assert client.get("/api/state", token=None)[0] == 401
    assert client.get("/api/state", token="wrong")[0] == 401
    assert client.get("/thumb/1", token=None)[0] == 401
    assert client.get("/photo/1", token="x")[0] == 401
    assert client.get("/face/1", token=None)[0] == 401
    assert client.post("/api/root", {"path": "/"}, token=None)[0] == 401
    st, d = client.get("/api/state")
    assert st == 200 and d["root"] is None


def test_other_files_not_served(client):
    for p in ("/mock_server.py", "/web/app.js", "/../server.py", "/%2e%2e/server.py", "/index.html/../x"):
        assert client.get(p, token=None)[0] == 404, p
        assert client.get(p)[0] == 404, p


def test_bad_host_and_origin_403(server, client):
    assert client.get("/api/state", host="evil.com")[0] == 403
    assert client.get("/api/state", host=f"127.0.0.1:{server.port + 1}")[0] == 403
    assert client.get("/", token=None, host="evil.com:80")[0] == 403
    assert client.get("/api/state", origin="http://evil.com")[0] == 403
    assert client.post("/api/scope", {"include": []}, origin=f"http://localhost:{server.port + 1}")[0] == 403
    assert client.get("/api/state", host=f"localhost:{server.port}", origin=f"http://localhost:{server.port}")[0] == 200


def test_ids_only_no_paths(rooted, client):
    assert client.get("/thumb/abc")[0] == 400
    assert client.get("/thumb/..%2F..%2Fetc%2Fpasswd")[0] == 400
    assert client.get("/photo/999999")[0] == 404
    assert client.get("/api/groups/x")[0] == 400
    assert client.post("/api/decide", {"ids": ["2025/misc/a.jpg"], "state": "drop"})[0] == 400
    assert client.get("/api/dirs?path=../")[0] == 400
    assert client.get("/api/dirs?path=/etc")[0] == 400                  # 루트 고정 뒤 절대경로 거부
    assert client.post("/api/scope", {"include": ["../"]})[0] == 400
    assert client.post("/api/scope", {"include": ["/etc"]})[0] == 400


def test_dirs_before_root_only_under_volumes(client):
    st, d = client.get("/api/dirs?path=/Volumes")
    assert st == 200 and d["path"] == "/Volumes" and d["parent"] is None
    for x in d["dirs"]:
        assert x["path"].startswith("/Volumes/")
    for bad in ("/Users", "/", "/Volumes/../Users", "/Volumesx", "Volumes", "../"):
        st, e = client.get("/api/dirs?path=" + bad)
        assert st == 400 and e["error"]["code"] == "outside_volumes", bad
    st, d = client.get("/api/dirs")
    assert st == 200 and d["path"] == "/Volumes"


def test_root_refused_and_needs_confirm(server, client, root, tmp_path):
    st, e = client.post("/api/root", {"path": str(tmp_path / "home")})
    assert st == 400 and e["error"]["code"] == "root_refused"
    st, e = client.post("/api/root", {"path": "relative/path"})
    assert st == 400
    st, e = client.post("/api/root", {"path": str(root)})                # /Volumes 밖 → 확인 필요
    assert st == 409 and e["error"]["code"] == "needs_confirm"
    assert client.get("/api/state")[1]["root"] is None


def test_root_fixed_dirs_relative_and_scope(rooted, client):
    st, d = client.get("/api/state")
    assert d["root"] == os.path.realpath(rooted) and d["preflight"]["writable"] is True
    assert all({"code", "level", "text"} <= set(w) for w in d["preflight"]["warnings"])
    st, d = client.get("/api/dirs?path=")
    assert st == 200 and [x["name"] for x in d["dirs"]] == ["2024", "2025"]   # _organizer 는 안 보임
    st, d = client.get("/api/dirs?path=2025")
    assert {x["path"] for x in d["dirs"]} == {"2025/20250301_trip", "2025/misc"}
    assert client.post("/api/analyze", {})[0] == 400                      # 범위 없음
    st, d = client.post("/api/scope", {"include": ["2025"]})
    assert st == 200 and d["scope"] == ["2025"]
    assert client.get("/api/state")[1]["scope"] == ["2025"]


def wait_job(client, timeout=120):
    t = time.time()
    while time.time() - t < timeout:
        st, d = client.get("/api/state")
        if not d["job"]["running"]:
            return d
        time.sleep(0.2)
    raise AssertionError("분석이 끝나지 않음")


def by_rel(items, rel):
    return next(i for i in items if i["rel"] == rel)


def test_full_flow(rooted, client, server):
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    st, d = client.post("/api/analyze", {})
    assert st == 200 and d["job"]["running"]
    s = wait_job(client)
    assert s["job"]["error"] is None, s["job"]
    assert s["job"]["candidates_ready"] is True
    assert s["counts"]["items"] == 6 and s["counts"]["candidates"] >= 2

    # 후보: 이유 없이 부르면 첫 이유(dup)
    st, c = client.get("/api/candidates")
    assert st == 200 and c["reason"] == "dup"
    assert {"reasons", "page", "pages", "total", "score_range", "sure", "items"} <= set(c)
    assert c["sure"] is True
    rels = {i["rel"] for i in c["items"]}
    assert rels == {"2025/misc/a.jpg", "2025/misc/b.jpg"}
    a, b = by_rel(c["items"], "2025/misc/a.jpg"), by_rel(c["items"], "2025/misc/b.jpg")
    assert a["decision"] == "none" and a["no_bulk"] is False and a["protected"] is False
    assert b["no_bulk"] is True
    assert isinstance(a["reasons"][0]["detail"], str) and a["size"] > 0
    assert all("2024" not in i["rel"] for i in c["items"])

    # 묶음
    st, g = client.get(f"/api/groups/{a['group_id']}")
    assert st == 200 and g["kind"] == "dup" and g["best"] != a["id"]
    assert {m["rel"] for m in g["members"]} == {"2025/20250301_trip/a.jpg", "2025/misc/a.jpg"}
    assert set(g["members"][0]) >= {"id", "thumb", "rel", "size", "reasons", "decision", "protected", "no_bulk"}

    # 썸네일·사진(id 로만)
    st, img = client.get(a["thumb"])
    assert st == 200 and img[:2] == b"\xff\xd8"
    assert client.get(f"/thumb/{a['id']}?s=1024")[0] == 200
    assert client.get(f"/photo/{a['id']}")[0] == 200

    # 제안대로: no_bulk(b) 는 빠지고 실제로 바꾼 ids 만
    st, r = client.post("/api/decide-group", {"group_id": a["group_id"]})
    assert st == 200 and r["ids"] == [a["id"]]
    st, r = client.post("/api/decide-group", {"group_id": b["group_id"]})
    assert st == 200 and r["ids"] == [] and b["id"] in r["skipped"]
    # 일괄(bulk) 도 서버가 no_bulk 를 거른다
    st, r = client.post("/api/decide", {"ids": [b["id"]], "state": "drop", "bulk": True})
    assert st == 200 and r["ids"] == []
    assert client.post("/api/decide", {"ids": [b["id"]], "state": "maybe"})[0] == 400
    assert client.post("/api/decide", {"ids": [a["id"]], "state": "keep", "bulk": True})[0] == 400

    # 비슷한/연사 묶음이면 decide-group 400
    db = server.app.db
    with db.transaction() as tx:
        gid = tx.execute("INSERT INTO groups(kind, best) VALUES('similar', ?)", (a["id"],)).lastrowid
    st, e = client.post("/api/decide-group", {"group_id": gid})
    assert st == 400 and e["error"]["code"] == "not_dup"

    # 흐림 후보: 개별 결정
    st, bl = client.get("/api/candidates?reason=blurry")
    assert st == 200 and bl["sure"] is False
    blur = by_rel(bl["items"], "2025/misc/blur.jpg")
    assert client.post("/api/decide", {"ids": [blur["id"]], "state": "drop"})[1]["ids"] == [blur["id"]]
    assert by_rel(client.get("/api/candidates?reason=blurry")[1]["items"], "2025/misc/blur.jpg")["decision"] == "drop"

    # 바구니
    st, bk = client.get("/api/basket")
    if st == 503:
        pytest.skip("moves 없음")
    assert st == 200 and bk["count"] == 2 and bk["confirm_token"]
    assert bk["all_members_dropped_groups"] == 0
    assert "ids" not in bk

    # 토큰 틀리면 409
    st, e = client.post("/api/move", {"confirm_token": "nope"})
    assert st == 409 and e["error"]["code"] in ("token", "token_changed")
    st, mv = client.post("/api/move", {"confirm_token": bk["confirm_token"]})
    assert st == 200 and mv["moved"] == 2 and mv["batch"]
    trash = rooted / config.TRASH_DIRNAME
    assert (trash / "2025/misc/a.jpg").exists() and not (rooted / "2025/misc/a.jpg").exists()
    st, c2 = client.get("/api/candidates?reason=dup")
    assert {i["rel"] for i in c2["items"]} == {"2025/misc/b.jpg"}

    # 기록
    st, h = client.get("/api/history")
    assert st == 200 and set(h) >= {"moves", "xmp", "reconcile", "conflicts"}
    m = h["moves"][0]
    assert m["batch"] == mv["batch"] and m["count"] == 2 and m["state"] == "done" and m["bytes"] > 0

    # 되돌리기 → 원위치, 결정은 미결정
    st, u = client.post("/api/undo-move", {"batch": mv["batch"]})
    assert st == 200 and u["restored"] == 2
    assert (rooted / "2025/misc/a.jpg").exists()
    st, c3 = client.get("/api/candidates?reason=dup")
    assert by_rel(c3["items"], "2025/misc/a.jpg")["decision"] == "none"
    assert client.get("/api/history")[1]["moves"][0]["state"] == "undone"
    assert client.post("/api/undo-move", {"batch": mv["batch"]})[0] == 400


def test_all_members_dropped_warning(rooted, client):
    client.post("/api/scope", {"include": ["2025"]})
    client.post("/api/analyze", {})
    wait_job(client)
    c = client.get("/api/candidates?reason=dup")[1]
    a = by_rel(c["items"], "2025/misc/a.jpg")
    g = client.get(f"/api/groups/{a['group_id']}")[1]
    ids = [m["id"] for m in g["members"]]
    assert client.post("/api/decide", {"ids": ids, "state": "drop"})[1]["ids"] == ids
    st, bk = client.get("/api/basket")
    if st == 503:
        pytest.skip("moves 없음")
    assert bk["all_members_dropped_groups"] == 1


def test_cancel_and_state_shape(rooted, client):
    st, d = client.get("/api/state")
    assert set(d["job"]) >= {"step", "done", "total", "running", "error"}
    assert set(d["counts"]) >= {"items", "candidates", "decided_drop", "faces", "persons"}
    assert "model_ready" in d
    assert client.post("/api/cancel", {})[0] == 200
    st, p = client.get("/api/people")                                   # faces(T4) 있으면 연결, 없으면 503
    assert st in (200, 503)
    if st == 200:
        assert "persons" in p
    assert client.get("/api/xmp/preview")[0] in (200, 503)
    assert client.get("/face/999999")[0] in (404, 503)


def test_second_server_refused_by_lock(rooted, server):
    """같은 맥에서 살아 있는 다른 프로세스가 LOCK 을 쥐고 있으면 두 번째 서버는 시작 거부(P9)."""
    env = dict(os.environ, BROWSER="none")
    p = subprocess.run([sys.executable, "-m", "phototidy", "serve", "--port", "0", "--no-browser",
                        "--root", str(rooted)], cwd=str(REPO), env=env, capture_output=True, text=True,
                       timeout=60)
    assert p.returncode == 1
    assert "이미 실행 중" in p.stderr
    # 첫 서버의 LOCK 은 그대로
    from phototidy import preflight
    assert preflight.read_lock(os.path.realpath(rooted))["pid"] == os.getpid()


def test_lock_released_on_close(tmp_path, root):
    from phototidy import preflight
    make_tree(root)
    srv = Server(0, App(home=str(tmp_path / "h")))
    srv.app.set_root(str(root), confirm=True)
    assert preflight.read_lock(os.path.realpath(root))["pid"] == os.getpid()
    srv.close()
    assert preflight.read_lock(os.path.realpath(root)) is None
