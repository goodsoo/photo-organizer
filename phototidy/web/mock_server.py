"""phototidy 웹 화면용 목(mock) 서버.

실제 서버(phototidy/server.py)가 생기기 전에 화면을 만들고 확인하려고 쓴다.
계획서 §6.3 + §13 의 API 경로·필드를 가짜 데이터로 응답한다. 썸네일은 PIL 로 그때그때 합성(회색).

    python phototidy/web/mock_server.py [--port 8790] [--preset working|fresh|readonly|empty]

시작하면 토큰이 붙은 URL 을 출력한다(브라우저는 열지 않는다).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from PIL import Image, ImageDraw, ImageFilter

WEB = Path(__file__).resolve().parent
PAGE = 60
STATIC = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
CTYPE = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}

FAKE_FS = {
    "/Volumes": ["Macintosh HD", "WD 150603", "WD 260618"],
    "/Volumes/Macintosh HD": ["Users", "Applications"],
    "/Volumes/WD 150603": ["사진", "백업"],
    "/Volumes/WD 150603/사진": ["2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026",
                                "_albums", "_audio", "_family", "_screenshots", "_video"],
    "/Volumes/WD 150603/백업": [],
    "/Volumes/WD 260618": ["사진"],
    "/Volumes/WD 260618/사진": ["2024", "2025", "2026"],
}

REASON_ORDER = ["dup", "similar", "burst", "blur", "dark", "screenshot", "claude"]


class Mock:
    def __init__(self, preset: str):
        self.lock = threading.Lock()
        self.preset = preset
        self.rng = random.Random(7)
        self.items: dict[int, dict] = {}
        self.groups: dict[int, dict] = {}
        self.by_reason: dict[str, list[int]] = {r: [] for r in REASON_ORDER}
        self.moves: list[dict] = []
        self.root = None
        self.scope: list[str] = []
        self.preflight = None
        self.job = {"step": None, "done": 0, "total": 0, "running": False, "error": None}
        self.model_ready = False
        self.thumb_cache: dict[tuple, bytes] = {}
        if preset != "fresh":
            self._set_root("/Volumes/WD 150603/사진", writable=preset != "readonly")
            if preset != "readonly":
                self.scope = ["2025"]
        if preset == "working":
            self._make_candidates()
            self.job = {"step": "quality", "done": 4120, "total": 9702, "running": True, "error": None}
            self._make_history()
            threading.Thread(target=self._tick, daemon=True).start()
        elif preset == "empty":
            self.job = {"step": "quality", "done": 312, "total": 312, "running": False, "error": None}

    # ---------- 데이터 ----------
    def _set_root(self, path: str, writable: bool = True):
        self.root = path
        warnings = []
        if not writable:
            self.preflight = {"fs": "ntfs", "writable": False, "warnings": [
                {"code": "read_only", "level": "block",
                 "text": "이 볼륨은 NTFS 라 쓸 수 없습니다. 분석 기록·이동·xmp 모두 저장할 곳이 없어 분석을 시작할 수 없습니다."}]}
            return
        warnings.append({"code": "exiftool_missing", "level": "warn",
                         "text": "exiftool 이 없어 촬영시각을 PIL 로만 읽습니다. 연사·라이브 사진 짝은 찾지 못합니다. brew install exiftool 후 다시 열면 됩니다."})
        self.preflight = {"fs": "hfs", "writable": True, "warnings": warnings}

    def _new_item(self, folder: str, reason: str | None, score: float, detail: str, group_id=None):
        iid = len(self.items) + 1
        w, h = self.rng.choice([(4032, 3024), (3024, 4032), (4032, 3024), (1170, 2532), (2048, 1536)])
        if reason == "screenshot":
            w, h = 1170, 2532
        name = f"IMG_{1000 + iid:04d}.{self.rng.choice(['HEIC', 'JPG', 'HEIC'])}"
        it = {"id": iid, "thumb": f"/thumb/{iid}?s=320", "rel": f"{folder}/{name}",
              "size": self.rng.randint(900_000, 5_800_000), "w": w, "h": h,
              "reasons": [] if reason is None else [{"reason": reason, "score": round(score, 2), "detail": detail}],
              "decision": "none", "protected": False, "group_id": group_id, "moved": False,
              "look": reason or "plain", "tone": self.rng.randint(70, 200), "seed": self.rng.randint(0, 10**6)}
        self.items[iid] = it
        return it

    def _make_candidates(self):
        r = self.rng
        folders = ["2025/20250412_벚꽃", "2025/_phone", "2025/20250803_제주", "2025/20251124_돌잔치"]
        # 완전중복: 정리 폴더 사본이 대표, _phone 사본이 후보
        for g in range(1, 15):
            gid = 1000 + g
            best = self._new_item(folders[r.randint(0, 3)], None, 0, "", gid)
            mem = [best["id"]]
            for _ in range(r.choice([1, 1, 2])):
                c = self._new_item("2025/_phone", "dup", 1.0, f"{best['rel']} 와 같은 파일", gid)
                c["look"], c["tone"], c["seed"] = "plain", best["tone"], best["seed"]
                c["size"] = best["size"]
                if g == 3:
                    c["reasons"][0]["detail"] += " · 이 사본에만 인물/위치 정보"
                    c["protected"] = True
                mem.append(c["id"])
                self.by_reason["dup"].append(c["id"])
            self.groups[gid] = {"kind": "dup", "best": best["id"], "members": mem}
        # 비슷한 사진
        for g in range(1, 9):
            gid = 2000 + g
            folder = folders[r.randint(0, 3)]
            n = r.randint(3, 6)
            mem, tone, seed = [], r.randint(80, 190), r.randint(0, 10**6)
            best_k = r.randint(0, n - 1)
            for k in range(n):
                cand = k != best_k
                it = self._new_item(folder, "similar" if cand else None, round(0.9 - g * 0.05, 2),
                                    f"{n}장이 {r.randint(3, 40)}초 안에 촬영", gid)
                it["look"], it["tone"], it["seed"] = "plain", tone + k * 4, seed
                mem.append(it["id"])
                if cand:
                    self.by_reason["similar"].append(it["id"])
            self.groups[gid] = {"kind": "similar", "best": mem[best_k], "members": mem}
        # 흐림 140장(3페이지), 어두움, 스크린샷
        for k in range(140):
            s = 1 - k / 150
            self._push("blur", folders[k % 4], s, f"선명도 {int(4 + k * 0.18)} (기준 30 미만)")
        for k in range(23):
            self._push("dark", folders[k % 4], 0.95 - k * 0.03, f"평균 밝기 {8 + k // 2} · 암부 {70 - k}%")
        for k in range(75):
            self._push("screenshot", "2025/_phone", 0.98 - k * 0.006, "Apple Vision: screenshot" if k % 3 else "Apple Vision: document")
        # 결정 몇 개
        for iid in self.by_reason["blur"][:9]:
            self.items[iid]["decision"] = "drop"
        self.items[self.by_reason["blur"][4]]["decision"] = "keep"
        self.items[self.by_reason["blur"][2]]["protected"] = True
        for iid in self.by_reason["dup"][:3]:
            self.items[iid]["decision"] = "drop"

    def _push(self, reason, folder, score, detail):
        it = self._new_item(folder, reason, score, detail)
        self.by_reason[reason].append(it["id"])

    def _make_history(self):
        self.moves = [
            {"batch": "20261228-2210", "at": "2026-12-28T22:10:00", "count": 312, "bytes": 4_400_000_000,
             "state": "undone", "items": []},
            {"batch": "20261229-0105", "at": "2026-12-29T01:05:00", "count": 41, "bytes": 182_000_000,
             "state": "done", "items": []},
        ]
        self.xmp = [{"batch": "x-20261228-2300", "at": "2026-12-28T23:00:00", "written": 1238, "created": 12,
                     "conflicts": 2, "state": "done"}]
        self.conflicts = [
            {"rel": "2025/20250803_제주/IMG_3301.HEIC", "xmp_name": "민수", "app_name": "민호", "batch": "x-20261228-2300"},
            {"rel": "2025/20250803_제주/IMG_3318.HEIC", "xmp_name": "지현", "app_name": "지은", "batch": "x-20261228-2300"},
        ]
        self.reconcile = [
            {"batch": "20261229-0105", "rel": "2025/_phone/IMG_0912.JPG", "kind": "dst_missing",
             "text": "_삭제예정/ 에 없음. 직접 비운 것으로 보입니다."}]

    def _tick(self):
        while True:
            time.sleep(1)
            with self.lock:
                j = self.job
                if j["running"]:
                    j["done"] = min(j["total"], j["done"] + 7)
                    if j["done"] >= j["total"]:
                        j["running"] = False
                        if j["step"] == "model":
                            self.model_ready = True

    # ---------- 응답 ----------
    def state(self):
        cand = sum(1 for r in REASON_ORDER for i in self.by_reason[r] if not self.items[i]["moved"])
        return {"root": self.root, "scope": self.scope, "preflight": self.preflight, "job": dict(self.job),
                "counts": {"items": 9702 if self.preset == "working" else (312 if self.preset == "empty" else 0),
                           "candidates": cand,
                           "decided_drop": sum(1 for i in self.items.values() if i["decision"] == "drop" and not i["moved"]),
                           "faces": 0, "persons": 4 if self.root else 0},
                "model_ready": self.model_ready}

    def dirs(self, path: str):
        if self.root is None:
            p = path or "/Volumes"
            if not p.startswith("/Volumes"):
                return 400, {"error": {"code": "outside_volumes", "message": "/Volumes 아래만 볼 수 있습니다"}}
            names = FAKE_FS.get(p.rstrip("/") or "/Volumes")
            if names is None:
                return 404, {"error": {"code": "not_found", "message": "폴더가 없습니다"}}
            parent = None if p == "/Volumes" else p.rsplit("/", 1)[0]
            return 200, {"path": p, "parent": parent, "dirs": [{"name": n, "path": f"{p}/{n}"} for n in names]}
        if path not in ("", "."):
            return 200, {"path": path, "parent": "", "dirs": []}
        names = FAKE_FS.get(self.root, [])
        return 200, {"path": "", "parent": None, "dirs": [{"name": n, "path": n} for n in names]}

    def candidates(self, reason: str | None, page: int):
        reasons = [{"reason": r, "count": sum(1 for i in self.by_reason[r] if not self.items[i]["moved"])} for r in REASON_ORDER]
        if not reason:
            reason = next((x["reason"] for x in reasons if x["count"]), "dup")
        ids = [i for i in self.by_reason.get(reason, []) if not self.items[i]["moved"]]
        if reason not in ("dup", "similar", "burst"):
            ids.sort(key=lambda i: -self.items[i]["reasons"][0]["score"])
        pages = max(1, (len(ids) + PAGE - 1) // PAGE)
        page = max(1, min(page, pages))
        chunk = ids[(page - 1) * PAGE: page * PAGE]
        scores = [self.items[i]["reasons"][0]["score"] for i in chunk]
        sure = bool(chunk) and (reason == "dup" or (reason == "screenshot" and min(scores) >= 0.8))
        return {"reason": reason, "reasons": reasons, "page": page, "pages": pages, "total": len(ids),
                "score_range": [min(scores), max(scores)] if scores else None, "sure": sure,
                "items": [self.pub(i) for i in chunk]}

    def pub(self, iid):
        it = self.items[iid]
        return {k: it[k] for k in ("id", "thumb", "rel", "size", "reasons", "decision", "protected", "group_id")}

    def group(self, gid):
        g = self.groups.get(gid)
        if not g:
            return 404, {"error": {"code": "not_found", "message": "묶음이 없습니다"}}
        return 200, {"id": gid, "kind": g["kind"], "best": g["best"],
                     "members": [self.pub(m) for m in g["members"] if not self.items[m]["moved"]]}

    def basket(self):
        drop = sorted(i["id"] for i in self.items.values() if i["decision"] == "drop" and not i["moved"])
        n = len(drop)
        tok = hashlib.sha1(json.dumps(drop).encode()).hexdigest()[:16]
        return {"count": n, "bytes": sum(self.items[i]["size"] for i in drop), "companions": n * 2 // 3,
                "named_faces": min(n, 2), "protected_skipped": 1 if n else 0, "confirm_token": tok,
                "edited_count": 1 if n > 5 else 0, "raw_count": 1 if n > 7 else 0,
                "info_only_here_count": sum(1 for i in drop if self.items[i]["protected"])}

    def move(self, token):
        b = self.basket()
        if not b["count"]:
            return 400, {"error": {"code": "empty", "message": "바구니가 비었습니다"}}
        if token != b["confirm_token"]:
            return 409, {"error": {"code": "conflict", "message": "확인창을 연 뒤 바구니가 바뀌었습니다. 다시 확인하세요."}}
        drop = [i for i in self.items.values() if i["decision"] == "drop" and not i["moved"]]
        batch = time.strftime("%Y%m%d-%H%M%S")
        for i in drop:
            i["moved"] = True
        self.moves.insert(0, {"batch": batch, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "count": len(drop),
                              "bytes": b["bytes"], "state": "done", "items": [i["id"] for i in drop]})
        return 200, {"batch": batch, "moved": len(drop), "skipped": []}

    def undo(self, batch):
        m = next((x for x in self.moves if x["batch"] == batch), None)
        if not m or m["state"] != "done":
            return 400, {"error": {"code": "not_undoable", "message": "되돌릴 수 없는 묶음입니다"}}
        for iid in m["items"]:
            self.items[iid]["moved"] = False
            self.items[iid]["decision"] = "none"
        m["state"] = "undone"
        return 200, {"batch": batch, "restored": m["count"], "skipped": []}

    def history(self):
        if not hasattr(self, "xmp"):
            self.xmp, self.conflicts, self.reconcile = [], [], []
        return {"moves": [{k: v for k, v in m.items() if k != "items"} for m in self.moves],
                "xmp": self.xmp, "conflicts": self.conflicts, "reconcile": self.reconcile}

    def people(self):
        persons = [] if not self.root else [
            {"id": 1, "name": "엄마", "count": 1203, "source": "xmp"},
            {"id": 2, "name": "아빠", "count": 980, "source": "xmp"},
            {"id": 3, "name": "민수", "count": 412, "source": "xmp"},
            {"id": 4, "name": "지현 & 지은", "count": 77, "source": "xmp"}]
        return {"persons": persons, "clusters": [], "suggestions": [], "unknown_count": 0}

    # ---------- 이미지 ----------
    def image(self, iid: int, size: int) -> bytes | None:
        it = self.items.get(iid)
        if not it:
            return None
        key = (iid, size)
        if key in self.thumb_cache:
            return self.thumb_cache[key]
        w, h = it["w"], it["h"]
        sc = size / max(w, h)
        W, H = max(1, int(w * sc)), max(1, int(h * sc))
        r = random.Random(it["seed"])
        t = it["tone"]
        img = Image.new("L", (W, H), t)
        d = ImageDraw.Draw(img)
        look = it["look"]
        if look == "screenshot":
            img.paste(236, (0, 0, W, H))
            d.rectangle((0, 0, W, int(H * 0.06)), fill=210)
            y = int(H * 0.1)
            while y < H * 0.92:
                d.rectangle((int(W * 0.08), y, int(W * r.uniform(0.4, 0.92)), y + max(2, H // 90)), fill=150)
                y += max(6, H // 28)
        else:
            for k in range(H):
                d.line((0, k, W, k), fill=max(0, min(255, int(t + 40 - 80 * k / H))))
            for _ in range(5):
                x0, y0 = r.uniform(-0.2, 0.9) * W, r.uniform(0.1, 1) * H
                x1, y1 = x0 + r.uniform(0.1, 0.6) * W, y0 + r.uniform(0.1, 0.5) * H
                f = max(0, min(255, t + r.randint(-70, 60)))
                (d.ellipse if r.random() < 0.5 else d.rectangle)((x0, y0, x1, y1), fill=f)
            if look == "blur":
                img = img.filter(ImageFilter.GaussianBlur(max(2, W / 40)))
            if look == "dark":
                img = img.point(lambda v: v // 7)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=80)
        data = buf.getvalue()
        self.thumb_cache[key] = data
        return data


def make_handler(mock: Mock, token: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _authed(self):
            if self.headers.get("X-Token") != token:
                self._json(403, {"error": {"code": "token", "message": "토큰이 맞지 않습니다. 터미널에 나온 주소로 다시 여세요."}})
                return False
            return True

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            p = unquote(u.path)
            if p in STATIC:
                f = WEB / STATIC[p]
                return self._send(200, f.read_bytes(), CTYPE[f.suffix])
            if not self._authed():
                return
            with mock.lock:
                if p == "/api/state":
                    return self._json(200, mock.state())
                if p == "/api/dirs":
                    return self._json(*mock.dirs(q.get("path", "")))
                if p == "/api/candidates":
                    return self._json(200, mock.candidates(q.get("reason"), int(q.get("page", 1) or 1)))
                if p.startswith("/api/groups/"):
                    return self._json(*mock.group(int(p.rsplit("/", 1)[1])))
                if p == "/api/basket":
                    return self._json(200, mock.basket())
                if p == "/api/history":
                    return self._json(200, mock.history())
                if p == "/api/people":
                    return self._json(200, mock.people())
                if p.startswith("/thumb/") or p.startswith("/photo/"):
                    size = 1024 if p.startswith("/photo/") else (320 if q.get("s") == "320" else 1024)
                    data = mock.image(int(p.rsplit("/", 1)[1]), size)
                    if data is None:
                        return self._json(404, {"error": {"code": "not_found", "message": "사진이 없습니다"}})
                    return self._send(200, data, "image/jpeg")
            self._json(404, {"error": {"code": "not_found", "message": p}})

        def do_POST(self):
            if not self._authed():
                return
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json(400, {"error": {"code": "bad_json", "message": "JSON 이 아닙니다"}})
            p = urlparse(self.path).path
            time.sleep(0.05)
            with mock.lock:
                if p == "/api/root":
                    if mock.root:
                        return self._json(409, {"error": {"code": "root_fixed", "message": "루트는 이미 정해졌습니다"}})
                    path = body.get("path", "")
                    if "Mobile Documents" in path or not path.startswith("/Volumes/"):
                        return self._json(400, {"error": {"code": "root_refused", "message": "iCloud·사진 보관함·홈 폴더는 루트로 쓸 수 없습니다"}})
                    mock._set_root(path)
                    return self._json(200, {"root": mock.root, "preflight": mock.preflight})
                if p == "/api/scope":
                    mock.scope = list(body.get("include", []))
                    return self._json(200, {"scope": mock.scope})
                if p == "/api/analyze":
                    if not mock.scope:
                        return self._json(400, {"error": {"code": "no_scope", "message": "범위를 하나 이상 고르세요"}})
                    if not mock.by_reason["blur"]:
                        mock._make_candidates()
                    mock.job = {"step": "scan", "done": 0, "total": 9702, "running": True, "error": None}
                    return self._json(200, {"job": mock.job})
                if p == "/api/cancel":
                    mock.job["running"] = False
                    return self._json(200, {"job": mock.job})
                if p == "/api/decide":
                    state = body.get("state")
                    if state not in ("none", "drop", "keep"):
                        return self._json(400, {"error": {"code": "bad_state", "message": state}})
                    ids = [i for i in body.get("ids", []) if i in mock.items]
                    for i in ids:
                        mock.items[i]["decision"] = state
                    return self._json(200, {"updated": len(ids)})
                if p == "/api/decide-group":
                    g = mock.groups.get(body.get("group_id"))
                    if not g:
                        return self._json(404, {"error": {"code": "not_found", "message": "묶음이 없습니다"}})
                    if g["kind"] != "dup":
                        return self._json(400, {"error": {"code": "not_dup", "message": "완전중복 묶음만 제안대로 할 수 있습니다"}})
                    ids = []
                    for m in g["members"]:
                        if m != g["best"] and mock.items[m]["decision"] == "none":
                            mock.items[m]["decision"] = "drop"
                            ids.append(m)
                    return self._json(200, {"updated": len(ids), "ids": ids})
                if p == "/api/move":
                    return self._json(*mock.move(body.get("confirm_token")))
                if p == "/api/undo-move":
                    return self._json(*mock.undo(body.get("batch")))
                if p == "/api/xmp/undo":
                    x = next((x for x in mock.history()["xmp"] if x["batch"] == body.get("batch")), None)
                    if not x:
                        return self._json(404, {"error": {"code": "not_found", "message": "xmp 묶음이 없습니다"}})
                    x["state"] = "undone"
                    return self._json(200, {"batch": x["batch"], "removed": x["written"]})
                if p == "/api/model/download":
                    mock.job = {"step": "model", "done": 0, "total": 280, "running": True, "error": None}
                    return self._json(200, {"started": True})
            self._json(404, {"error": {"code": "not_found", "message": p}})

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--preset", default="working", choices=["working", "fresh", "readonly", "empty"])
    ap.add_argument("--token", default=None)
    a = ap.parse_args()
    token = a.token or secrets.token_urlsafe(16)
    mock = Mock(a.preset)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(mock, token))
    print(f"http://127.0.0.1:{a.port}/?t={token}#/start", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
