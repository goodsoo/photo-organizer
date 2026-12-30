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


def wait_analyzed(client, timeout=120):
    """분석이 오류 없이 끝나고 후보가 준비됐는지까지 확인(F9: 분석 실패가 빈 후보 IndexError 로 숨지 않게)."""
    s = wait_job(client, timeout)
    assert s["job"]["error"] is None, s["job"]
    assert s["job"]["candidates_ready"] and s["job"]["finished"], s["job"]
    return s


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
    wait_analyzed(client)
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
    server.app.ensure_db()                                               # LOCK 은 DB 를 만들 때 잡는다(F6)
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
    srv.app.ensure_db()
    assert preflight.read_lock(os.path.realpath(root))["pid"] == os.getpid()
    srv.close()
    assert preflight.read_lock(os.path.realpath(root)) is None


# ---------------------------------------------------------------- 사람 API (T7b)

from PIL import Image                                                    # noqa: E402

from phototidy import faces                                              # noqa: E402
from phototidy.scan import scan_into_db                                  # noqa: E402
from tests.conftest import make_image                                    # noqa: E402
from tests.test_faces import FakeEngine, person_emb, xmp_with_regions    # noqa: E402


@pytest.fixture
def people_srv(tmp_path, root):
    """모델 없는 app_root + 얼굴 합성 트리(A 4장·B 3장·C 3장, A_0·B_0 에 xmp 이름 영역)."""
    home = tmp_path / "home"
    home.mkdir()
    srv = Server(0, App(home=str(home), app_root=tmp_path / "app"))
    srv.start_background()
    y = root / "2025"
    box = [0.3, 0.2, 0.6, 0.6]
    table, k = {}, 0
    for label, base, cnt in (("A", 0, 4), ("B", 1, 3), ("C", 2, 3)):
        for j in range(cnt):
            k += 1
            make_image(y / f"{label}_{j}.jpg", k)
            table[f"{label}_{j}.jpg"] = [(box, 0.9, person_emb(base, j))]
    (y / "A_0.jpg.xmp").write_text(xmp_with_regions([("에이", box)]), "utf-8")
    (y / "B_0.jpg.xmp").write_text(xmp_with_regions([("비", box)]), "utf-8")
    cl = Client(srv)
    assert cl.post("/api/root", {"path": str(root), "confirm": True})[0] == 200
    assert cl.post("/api/scope", {"include": ["2025"]})[0] == 200
    db = srv.app.ensure_db()                                             # 루트 고르기만으론 DB 를 안 만든다(F6)
    scan_into_db(db, str(root))
    eng = FakeEngine(table)

    def run():
        def image_for(iid, rel):
            eng.current = Path(rel).name
            return Image.new("RGB", (1000, 800), (128, 128, 128))
        faces.run_faces(db, root, eng, image_for=image_for)
    yield srv, cl, root, db, run
    srv.close()


def test_people_no_model_shows_xmp_names_and_license(people_srv):
    srv, cl, root, db, run = people_srv
    faces.read_xmp_people(db, root)                                      # 모델 없이도 하는 단계
    st, s = cl.get("/api/state")
    assert s["model_ready"] is False
    st, p = cl.get("/api/people")
    assert st == 200
    assert p["model_ready"] is False
    assert p["license_lines"] == list(faces.LICENSE_LINES)
    assert {(x["name"], x["count"], x["source"]) for x in p["persons"]} == {("에이", 1, "xmp"), ("비", 1, "xmp")}
    assert p["faces_total"] == 0 and p["unknown_faces"] == [] and p["clusters"] == [] and p["suggestions"] == []
    assert p["accuracy_note"] == "제안 정확도: 아직 검증 안 됨" and p["rotated_excluded"] == 0
    st, pv = cl.get("/api/xmp/preview")
    assert st == 200 and pv["photos"] == 0


def test_people_shape_assign_limit_reject_remove(people_srv):
    srv, cl, root, db, run = people_srv
    run()
    st, p = cl.get("/api/people")
    assert st == 200
    assert set(p) >= {"persons", "clusters", "suggestions", "unknown_count", "unknown_faces", "rotated_excluded",
                      "accuracy_note", "model_ready", "license_lines", "faces_total"}
    assert p["faces_total"] == 10
    assert len(p["suggestions"]) == 5
    assert set(p["suggestions"][0]) >= {"face_id", "item_id", "person_id", "name", "score"}
    assert len(p["clusters"]) == 1 and p["clusters"][0]["size"] == 3
    d = [f["dist"] for f in p["clusters"][0]["faces"]]
    assert d == sorted(d, reverse=True)                                   # 중심에서 먼 순
    fid = p["suggestions"][0]["face_id"]
    st, img = cl.get(f"/face/{fid}")
    assert st == 200 and img[:2] == b"\xff\xd8"
    # 61개는 거부(400), 아무것도 바뀌지 않음
    st, e = cl.post("/api/faces/assign", {"face_ids": list(range(1, 62)), "person_id": p["persons"][0]["id"]})
    assert st == 400 and e["error"]["code"] == "bad_request"
    assert cl.post("/api/faces/reject", {"face_ids": list(range(1, 62)), "person_id": 1})[0] == 400
    assert cl.post("/api/faces/remove", {"face_ids": list(range(1, 62))})[0] == 400
    assert cl.post("/api/faces/assign", {"face_ids": [fid], "person_id": 999999})[0] == 400
    assert len(cl.get("/api/people")[1]["suggestions"]) == 5
    # 아님 → 제안에서 빠지고 모르는 얼굴로
    g = p["suggestions"][0]
    st, r = cl.post("/api/faces/reject", {"face_ids": [g["face_id"]], "person_id": g["person_id"]})
    assert st == 200 and r == {"rejected": 1}
    p2 = cl.get("/api/people")[1]
    assert g["face_id"] not in {x["face_id"] for x in p2["suggestions"]}
    assert g["face_id"] in {x["face_id"] for x in p2["unknown_faces"]}
    # 묶음에서 빼기 → 모르는 얼굴
    out = p["clusters"][0]["faces"][0]["face_id"]
    assert cl.post("/api/faces/remove", {"face_ids": [out]})[1] == {"removed": 1}
    p3 = cl.get("/api/people")[1]
    assert out in {x["face_id"] for x in p3["unknown_faces"]}
    assert p3["unknown_count"] == len(p3["unknown_faces"]) == 2
    # 새 사람: 정확히 같은 이름(NFC·공백)은 기존 인물
    st, a = cl.post("/api/person", {"name": " 씨 "})
    assert st == 200 and a["created"] is True and a["name"] == "씨"
    assert cl.post("/api/person", {"name": "씨"})[1] == {"id": a["id"], "name": "씨", "created": False}
    assert cl.post("/api/person", {"name": "  "})[0] == 400


def test_xmp_preview_write_undo_via_api(people_srv):
    srv, cl, root, db, run = people_srv
    run()
    p = cl.get("/api/people")[1]
    by = {}
    for g in p["suggestions"]:
        by.setdefault(g["person_id"], []).append(g["face_id"])
    for pid, ids in by.items():                                           # 제안 확인 5
        assert cl.post("/api/faces/assign", {"face_ids": ids, "person_id": pid})[1] == {"assigned": len(ids)}
    pid = cl.post("/api/person", {"name": "씨"})[1]["id"]                 # 묶음 이름 3
    ids = [f["face_id"] for f in p["clusters"][0]["faces"]]
    assert cl.post("/api/faces/assign", {"face_ids": ids, "person_id": pid})[1] == {"assigned": 3}
    p = cl.get("/api/people")[1]
    assert p["clusters"] == [] and p["suggestions"] == []
    assert {x["name"]: x["count"] for x in p["persons"]} == {"에이": 4, "비": 3, "씨": 3}
    st, pv = cl.get("/api/xmp/preview")
    assert st == 200
    assert pv["photos"] == 8 and pv["suggest_confirmed"] == 5 and pv["cluster_named"] == 3
    assert {x["name"]: x["photos"] for x in pv["persons"]} == {"에이": 3, "비": 2, "씨": 3}
    a0 = (root / "2025" / "A_0.jpg.xmp").read_text("utf-8")
    st, w = cl.post("/api/xmp/write", {})
    assert st == 200 and w["written"] == 8 and w["created"] == 8 and w["conflicts"] == [] and w["errors"] == []
    assert (root / "2025" / "C_1.jpg.xmp").exists()
    assert (root / "2025" / "A_0.jpg.xmp").read_text("utf-8") == a0
    assert cl.get("/api/xmp/preview")[1]["photos"] == 0
    h = cl.get("/api/history")[1]
    row = next(x for x in h["xmp"] if x["batch"] == w["batch"])
    assert row["written"] == 8 and row["created"] == 8 and row["state"] == "done"
    st, u = cl.post("/api/xmp/undo", {"batch": w["batch"]})
    assert st == 200 and u["undone"] == 8 and u["failed"] == []
    assert not (root / "2025" / "C_1.jpg.xmp").exists()
    assert (root / "_organizer" / "xmp-backup" / w["batch"] / "undone" / "2025" / "C_1.jpg.xmp").exists()   # F12: 상대경로 유지
    assert (root / "2025" / "A_0.jpg.xmp").read_text("utf-8") == a0
    assert next(x for x in cl.get("/api/history")[1]["xmp"] if x["batch"] == w["batch"])["state"] == "undone"
    assert cl.get("/api/xmp/preview")[1]["photos"] == 8                    # 되돌리면 다시 기록 대상
    assert cl.post("/api/xmp/undo", {"batch": "nope"})[0] == 404


# ---------------------------------------------------------------- F4 리뷰 후속


@pytest.fixture
def scanned(rooted, server, client):
    """분석 없이 스캔만 + 범위 2025. 이유·묶음은 테스트가 직접 넣는다."""
    assert client.post("/api/scope", {"include": ["2025"]})[0] == 200
    db = server.app.ensure_db()
    scan_into_db(db, str(rooted))
    ids = {r["rel"]: r["id"] for r in db.conn().execute("SELECT id, rel FROM items")}
    return db, ids


def _reason(db, iid, reason, score, detail="{}"):
    with db.transaction() as tx:
        tx.execute("INSERT OR REPLACE INTO reasons(item_id, reason, score, detail) VALUES(?,?,?,?)",
                   (iid, reason, score, detail))


def test_bulk_only_dup_or_sure_screenshot(scanned, client):
    db, ids = scanned
    blur, plain, a = ids["2025/misc/blur.jpg"], ids["2025/misc/plain.jpg"], ids["2025/misc/a.jpg"]
    _reason(db, blur, "blurry", 0.9)
    _reason(db, plain, "screenshot", config.SCREENSHOT_SURE - 0.1)
    _reason(db, a, "dup", 1.0)
    st, r = client.post("/api/decide", {"ids": [blur, plain, a], "state": "drop", "bulk": True})
    assert st == 200 and r["ids"] == [a] and set(r["skipped"]) == {blur, plain}
    _reason(db, plain, "screenshot", config.SCREENSHOT_SURE)
    assert client.post("/api/decide", {"ids": [plain], "state": "drop", "bulk": True})[1]["ids"] == [plain]
    # 이유가 아예 없는 사진도 일괄 금지, 개별 결정은 됨
    other = ids["2025/20250301_trip/a.jpg"]
    assert client.post("/api/decide", {"ids": [other], "state": "drop", "bulk": True})[1]["ids"] == []
    assert client.post("/api/decide", {"ids": [blur], "state": "drop"})[1]["ids"] == [blur]


def test_decide_group_without_best_is_400(scanned, client):
    db, ids = scanned
    with db.transaction() as tx:
        gid = tx.execute("INSERT INTO groups(kind, best) VALUES('dup', NULL)").lastrowid
        tx.execute("INSERT INTO group_members(group_id, item_id) VALUES(?,?)", (gid, ids["2025/misc/a.jpg"]))
        tx.execute("INSERT INTO group_members(group_id, item_id) VALUES(?,?)",
                   (gid, ids["2025/20250301_trip/a.jpg"]))
    st, e = client.post("/api/decide-group", {"group_id": gid})
    assert st == 400 and e["error"]["code"] == "no_best"
    assert db.get_decision(ids["2025/misc/a.jpg"]) == "undecided"


def test_all_members_dropped_counts_only_scope(scanned, client, rooted):
    if client.get("/api/basket")[0] == 503:
        pytest.skip("moves 없음")
    db, ids = scanned
    save(base_image(9), rooted / "2024" / "copy.jpg")
    scan_into_db(db, str(rooted))
    ids = {r["rel"]: r["id"] for r in db.conn().execute("SELECT id, rel FROM items")}
    out = [ids["2024/other.jpg"], ids["2024/copy.jpg"]]                  # 범위 밖 묶음, 전원 버림
    with db.transaction() as tx:
        gid = tx.execute("INSERT INTO groups(kind, best) VALUES('dup', ?)", (out[0],)).lastrowid
        for i in out:
            tx.execute("INSERT INTO group_members(group_id, item_id) VALUES(?,?)", (gid, i))
    for i in out:
        db.set_decision(i, "drop")
    plain = ids["2025/misc/plain.jpg"]
    assert client.post("/api/decide", {"ids": [plain], "state": "drop"})[1]["ids"] == [plain]
    st, bk = client.get("/api/basket")
    assert st == 200 and bk["count"] == 1
    assert bk["all_members_dropped_groups"] == 0 and bk["group_blocked"] == 0
    # 범위를 넓히면 센다
    assert client.post("/api/scope", {"include": ["2024", "2025"]})[0] == 200
    bk = client.get("/api/basket")[1]
    assert bk["all_members_dropped_groups"] == 1 and bk["group_blocked"] == 2


def test_bad_content_length_400(server):
    import socket
    for bad in ("-1", "abc", "1.5", "+3"):
        s = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        s.sendall((f"POST /api/scope HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nX-Token: {server.app.token}\r\n"
                   f"Content-Length: {bad}\r\nConnection: close\r\n\r\n").encode())
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        assert data.startswith(b"HTTP/1.0 400") or data.startswith(b"HTTP/1.1 400"), (bad, data[:80])
        assert b"bad_length" in data


def test_last_root_remembered(tmp_path, root):
    make_tree(root)
    sd = tmp_path / "st.nosync"
    app = App(home=str(tmp_path / "h"), state_dir=sd)
    assert app.last_root() is None
    app.set_root(str(root), confirm=True)
    assert json.loads((sd / config.LAST_ROOT_FILE).read_text("utf-8")) == {"path": os.path.realpath(root)}
    assert app.state()["last_root"] is None                              # 지금 연 루트면 안 보임
    app.shutdown()
    app2 = App(home=str(tmp_path / "h"), state_dir=sd)
    assert app2.state()["last_root"] == os.path.realpath(root)
    (sd / config.LAST_ROOT_FILE).write_text(json.dumps({"path": str(tmp_path / "gone")}), "utf-8")
    assert app2.last_root() is None                                      # 폴더가 없으면(하드 빠짐) 안 보임
    (sd / config.LAST_ROOT_FILE).write_text("{broken", "utf-8")
    assert app2.last_root() is None


def test_app_js_shortcuts_use_code_outside_inputs():
    """한글 자판: 입력칸 밖에선 229 로 일찍 끝내지 않고 e.code 로 판정(F4). 정적 검사."""
    js = (REPO / "phototidy" / "web" / "app.js").read_text("utf-8")
    start = js.index("document.addEventListener('keydown'")
    body = js[start:js.index("\n});", start)]
    assert "keyCode === 229" not in body and "e.isComposing" not in body
    for code in ("KeyX", "KeyS", "KeyU", "KeyJ", "KeyK", "Space"):
        assert f"'{code}'" in body
    assert body.index("INPUT") < body.index("route !== 'cleanup'")


def test_moved_photo_leaves_people_and_counts_until_undo(people_srv):
    """옮긴 뒤 재스캔 → gone=1 이라 사람 탭·counts 에서 빠지고, 되돌리면 다시 보인다(F5)."""
    from phototidy import moves
    srv, cl, root, db, run = people_srv
    run()
    i = db.conn().execute("SELECT id FROM items WHERE rel LIKE '%C_0.jpg'").fetchone()[0]

    def seen():
        srv.app._counts = (0.0, None)
        p = cl.get("/api/people")[1]
        fids = {f["item_id"] for c in p["clusters"] for f in c["faces"]}
        fids |= {g["item_id"] for g in p["suggestions"]}
        return i in fids, cl.get("/api/state")[1]["counts"]["items"]

    assert seen() == (True, 10)
    st = os.stat(root / "2025/C_0.jpg")
    db.set_decision(i, "drop", st.st_size, st.st_mtime_ns)
    b = moves.basket_summary(db, root, None)
    res = moves.move_batch(db, root, b["confirm_token"])
    scan_into_db(db, str(root))
    assert db.conn().execute("SELECT gone FROM items WHERE id=?", (i,)).fetchone()[0] == 1
    assert seen() == (False, 9)
    moves.undo_batch(db, root, res.batch)
    assert db.conn().execute("SELECT gone FROM items WHERE id=?", (i,)).fetchone()[0] == 0
    assert seen() == (True, 10)


def _js_block(js: str, start: str, end: str) -> str:
    i = js.index(start)
    return js[i:js.index(end, i)]


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node 없음")
def test_app_js_cluster_page_and_partial_assign():
    """묶음은 60개씩만 보이고 이름은 보이는(빼지 않은) 얼굴에만, 청크 중 실패면 '앞의 N개만 저장됨'(F5). node 로 실행."""
    js = (REPO / "phototidy" / "web" / "app.js").read_text("utf-8")
    src = (_js_block(js, "const FACE_REQ_MAX", "\nconst P = {") + "\n"
           + _js_block(js, "function chunks(", "\nconst nfcTrim"))
    harness = src + r"""
let calls = [];
let failAt = 2;
async function api(path, body) {
  calls.push(body.face_ids.length);
  if (calls.length === failAt) throw new Error('서버 오류');
}
(async () => {
  const faces = Array.from({ length: 150 }, (_, i) => ({ face_id: i + 1 }));
  const pg = clusterPage(faces, new Set([1, 2]));
  const out = { shown: pg.shown.length, kept: pg.kept.length, total: pg.total, rest: pg.rest,
                firstKept: pg.kept[0].face_id, lastKept: pg.kept[pg.kept.length - 1].face_id };
  const ids = Array.from({ length: 130 }, (_, i) => i + 1);
  try { await assignFaces(ids, 7); out.err = null; } catch (e) { out.err = e.message; out.saved = e.saved; }
  out.calls = calls;
  calls = []; failAt = 1;
  try { await assignFaces(ids, 7); } catch (e) { out.err1 = e.message; out.saved1 = e.saved ?? null; }
  console.log(JSON.stringify(out));
})();
"""
    r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert (o["shown"], o["kept"], o["total"], o["rest"]) == (60, 58, 150, 90)
    assert (o["firstKept"], o["lastKept"]) == (3, 60)
    assert o["calls"] == [60, 60] and o["saved"] == 60 and o["err"].startswith("앞의 60개만 저장됨")
    assert o["err1"] == "서버 오류" and o["saved1"] is None              # 하나도 못 저장했으면 원래 오류 그대로


def test_app_js_cluster_header_and_license_contrast():
    """'N개 중 60개' 표시 + 라이선스 문구는 muted/small 이 아니라 본문색·일반 크기(F5). 정적 검사."""
    js = (REPO / "phototidy" / "web" / "app.js").read_text("utf-8")
    body = _js_block(js, "function renderClusters()", "\nasync function removeFace")
    assert "개 중 ${n(pg.shown.length)}개" in body and "for (const f of pg.shown)" in body
    assert "c.faces.filter" not in body                                    # 숨은 얼굴에 이름 붙이지 않음
    assert '<p class="lic">' in js and "small muted lic" not in js
    css = (REPO / "phototidy" / "web" / "style.css").read_text("utf-8")
    line = next(x for x in css.splitlines() if x.startswith(".lic "))
    assert "color: var(--ink)" in line and "font-size: 15px" in line

    def lum(h):
        v = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
        return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
    import re as _re
    ink = _re.search(r"--ink: (#[0-9A-Fa-f]{6})", css).group(1)
    panel = _re.search(r"--panel: (#[0-9A-Fa-f]{6})", css).group(1)
    a, b = sorted((lum(ink), lum(panel)))
    assert (b + 0.05) / (a + 0.05) >= 4.5


# ---------------------------------------------------------------- 끝내기 버튼


def test_quit_needs_token_and_calls_on_quit(server, client):
    import threading
    st, d = client.get("/api/state")
    assert d["can_quit"] is False
    assert client.post("/api/quit")[0] == 409            # serve 밖(on_quit 없음)에선 끌 수 없음
    fired = threading.Event()
    server.app.on_quit = fired.set
    assert client.get("/api/state")[1]["can_quit"] is True
    assert client.post("/api/quit", token=None)[0] == 401
    st, d = client.post("/api/quit")
    assert st == 200 and d["ok"] is True
    assert fired.wait(3)
