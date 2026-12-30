"""로컬 웹 서버: ThreadingHTTPServer(127.0.0.1) + 정적 화면 + JSON API (명세 §4 server · §10 · P1 · P2 · P5 · P8 · P9).

보안(P8):
- 127.0.0.1 에만 묶는다. 실행마다 `secrets.token_urlsafe` 토큰 — 시작 URL `?t=<토큰>` 로 1회 전달, 이후 헤더 `X-Token`.
- /api · /thumb · /photo · /face 는 X-Token 필수(없거나 틀리면 401).
- Host 헤더는 `127.0.0.1:<port>` · `localhost:<port>` 만, Origin 이 있으면 같은 출처만(아니면 403).
- 정적 파일은 정해진 3개(index.html · app.js · style.css)만 토큰 없이. 그 밖의 경로는 404.
- 루트는 `/api/root` 때 서버가 고정(바꾸면 옛 LOCK 해제 → 새 루트 LOCK). 사진은 id 로만 주고받는다(경로 안 받음).
- 종료 때 LOCK 해제(P9).

오류 응답은 언제나 {error:{code, message}}. 결정 값은 화면 기준 "none"|"drop"|"keep"(DB 는 undecided).
moves(T5)·faces(T4) 모듈이 없으면 해당 API 는 503.
"""
from __future__ import annotations

import hmac
import io
import json
import os
import secrets
import sqlite3
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import candidates, config, preflight
from .db import MOVED_DONE_IDS_SQL, MOVED_IDS_SQL, open_db
from .jobs import APP_ROOT, JobRunner, load_faces, scope_item_ids
from .scan import Scope, is_excluded_dir, nfc

WEB = Path(__file__).resolve().parent / "web"
STATIC = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
CTYPE = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8"}
MAX_BODY = 1 << 20
MAX_DECIDE_IDS = 2000
PEOPLE_UNKNOWN_MAX = 300               # 모르는 얼굴 보기에 내려 주는 최대 얼굴 수
PHOTO_EDGE = 2048
COUNTS_TTL = 2.0
UI_STATE = {"undecided": "none", "drop": "drop", "keep": "keep"}
DB_STATE = {"none": "undecided", "drop": "drop", "keep": "keep"}
OFFLINE_MSG = ("하드가 연결되어 있지 않습니다 ({root}). 하드를 다시 연결하면 그대로 이어집니다, "
               "앱을 끄지 않아도 됩니다.")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def load_moves():
    try:
        from . import moves
    except Exception:                                   # noqa: BLE001
        return None
    return moves


def _need(mod, name: str):
    if mod is None:
        raise ApiError(503, "not_ready", f"{name} 기능이 아직 준비되지 않았습니다")
    return mod


def _iso(ts) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(int(ts)))


# ====================================================================== 상태


class App:
    """서버 한 번 실행의 상태: 루트·DB·범위·작업·LOCK."""

    def __init__(self, token: str | None = None, app_root=APP_ROOT, home: str | None = None,
                 state_dir=None):
        self.token = token or secrets.token_urlsafe(24)
        self.app_root = Path(app_root)
        # 마지막 루트 기억 자리: 워크트리(앱 폴더) .state.nosync/ — 경로만, 개인 데이터 아님(F4).
        # 테스트는 PHOTOTIDY_STATE_DIR 로 임시 폴더를 준다.
        self.state_dir = Path(state_dir or os.environ.get("PHOTOTIDY_STATE_DIR")
                              or self.app_root / config.LAST_ROOT_STATE_DIR)
        self.home = home
        self.port = 0
        self.root: str | None = None
        self.db = None
        self.scope: list[str] = []
        self.preflight: dict | None = None
        self.lock_held = False
        self.force_lock = False
        self.job: JobRunner | None = None
        self.reconcile: list[dict] = []
        self.mutex = threading.RLock()
        self.on_quit = None                             # serve 가 채움(화면 "끝내기" → 프로세스 종료)
        self._counts = (0.0, None)

    # ------------------------------------------------------------ 루트
    def set_root(self, path: str, confirm: bool = False, force_lock: bool | None = None) -> dict:
        """루트 고정. 거부 경로면 400, 확인이 필요하면 409(needs_confirm). 점검에서 막히면 200 + block 경고.

        F6: 다시 부르면 기존 LOCK 을 풀고 새 루트로 바꾼다. 루트를 고르는 것만으로는 `_organizer/` 를 만들지 않는다 —
        이미 `_organizer/` 가 있는(전에 분석한) 루트만 열 때 LOCK·DB 를 잡고, 처음 보는 루트는 [분석 시작] 등
        DB 가 처음 필요할 때(`ensure_db`) 만든다."""
        if force_lock is None:
            force_lock = confirm
        if not isinstance(path, str) or not path.startswith("/"):
            raise ApiError(400, "bad_path", "절대경로가 필요합니다")
        if not os.path.isdir(path):
            raise ApiError(404, "not_found", "폴더가 없습니다, 하드가 연결되어 있는지 확인하세요")
        with self.mutex:
            if self.job and self.job.running():
                raise ApiError(409, "job_running", "분석 중에는 루트를 바꿀 수 없습니다, 먼저 멈추세요")
            rc = preflight.check_root(path, home=self.home)
            if rc.status == "reject":
                raise ApiError(400, "root_refused", rc.reason)
            pf = preflight.run_preflight(path, confirm_outside_volumes=confirm, home=self.home)
            other_host = [m for m in pf.needs_confirm if "다른 맥" in m]
            if pf.needs_confirm and not (confirm and (force_lock or not other_host)):
                raise ApiError(409, "needs_confirm", " · ".join(pf.needs_confirm))
            real = pf.root
            self._release()
            warnings = [{"code": _err_code(e), "level": "block", "text": e} for e in pf.errors
                        if "다른 맥" not in e]
            warnings += [{"code": "warn", "level": "warn", "text": w} for w in pf.warnings]
            self.root = real
            self.db = None
            self.job = None
            self.force_lock = force_lock
            self.scope = []
            self.reconcile = []
            self._counts = (0.0, None)
            self.preflight = {"fs": pf.fs, "writable": pf.writable and not pf.errors, "free_bytes": pf.free_bytes,
                              "warnings": warnings}
            if not pf.errors and not any(w["level"] == "block" for w in warnings):
                self._save_last_root(real)          # 점검 오류가 있는 루트는 기억하지 않음(F8)
            from .meta import find_exiftool
            if not pf.errors and not find_exiftool():
                warnings.append({"code": "exiftool_missing", "level": "warn",
                                 "text": "exiftool 이 없어 촬영시각을 PIL 로만 읽습니다. 연사·라이브 사진 짝은 "
                                         "찾지 못합니다. brew install exiftool 후 다시 열면 됩니다."})
            if not pf.errors and os.path.isdir(os.path.join(real, config.ORGANIZER_DIRNAME)):
                try:
                    self._open_db()
                except ApiError as e:
                    warnings.append({"code": "locked", "level": "block", "text": e.message})
                    self.preflight["writable"] = False
            return {"root": self.root, "preflight": self.preflight}

    def _open_db(self):
        """LOCK → DB 열기 → 작업·reconcile 준비. 실패(다른 프로세스·다른 맥 LOCK)면 ApiError 409(locked)."""
        real = self.root
        warnings = self.preflight["warnings"]
        lk = preflight.acquire_lock(real, force=bool(getattr(self, "force_lock", False)))
        if not lk.ok:
            host = lk.info.get("host")
            text = (f"다른 맥({host})에서 사용 중입니다 (LOCK {lk.info.get('time')})" if lk.status == "other_host"
                    else f"이미 실행 중인 phototidy 가 있습니다 (pid {lk.info.get('pid')})")
            raise ApiError(409, "locked", text)
        self.lock_held = True
        db = open_db(real)
        warnings += [{"code": "db", "level": "warn", "text": w} for w in db.warnings]
        self.db = db
        saved = None
        try:
            saved = json.loads(db.get_meta("scope") or "null")
        except ValueError:
            saved = None
        if self.scope:                                   # DB 가 생기기 전에 고른 범위(메모리) → DB 에 저장
            db.set_meta("scope", json.dumps(self.scope, ensure_ascii=False))
        elif isinstance(saved, list):
            self.scope = saved
        self.job = JobRunner(db, real, lambda: list(self.scope), self._invalidate, self.app_root)
        mv = load_moves()
        if mv is not None:
            try:
                self.reconcile = mv.reconcile(db, real)
            except Exception as e:                      # noqa: BLE001
                warnings.append({"code": "reconcile", "level": "warn", "text": f"이동 기록 점검 실패: {e}"})
        for r in self.reconcile:
            if r.get("level") == "warn":
                warnings.append({"code": "reconcile", "level": "warn", "text": r.get("message", "")})
        self._invalidate()
        return db

    def ensure_db(self):
        """루트의 `_organizer/`(LOCK·DB)를 처음 필요할 때 만든다(F6). 이미 열려 있으면 그대로."""
        with self.mutex:
            if self.root is None:
                raise ApiError(409, "no_root", "먼저 정리할 폴더(루트)를 고르세요")
            if self.db is not None:
                return self.need_db()
            if self.job and self.job.running():
                raise ApiError(409, "job_running", "다른 작업(모델 받기)이 끝난 뒤 다시 누르세요")
            off = self.offline_reason()
            if off:
                raise ApiError(503, "root_offline", off)
            if any(w.get("level") == "block" for w in (self.preflight or {}).get("warnings", [])):
                raise ApiError(409, "not_writable", "이 루트에는 쓸 수 없어 분석을 시작할 수 없습니다")
            return self._open_db()

    # ------------------------------------------------------------ 마지막 루트 (F4)
    def _last_root_file(self) -> Path:
        return self.state_dir / config.LAST_ROOT_FILE

    def _save_last_root(self, path: str) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            f = self._last_root_file()
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps({"path": path}, ensure_ascii=False), "utf-8")
            os.replace(tmp, f)
        except OSError:
            pass                                        # 기억 못 해도 기능엔 지장 없음

    def last_root(self) -> str | None:
        """지난번에 고른 루트 — 파일이 있고 그 폴더가 지금 있으며(하드 연결) 현재 루트가 아닐 때만."""
        try:
            d = json.loads(self._last_root_file().read_text("utf-8"))
        except (OSError, ValueError):
            return None
        path = d.get("path") if isinstance(d, dict) else None
        if not isinstance(path, str) or not path.startswith("/") or not os.path.isdir(path):
            return None
        if self.root is not None and os.path.realpath(path) == os.path.realpath(self.root):
            return None
        return path

    def _release(self) -> None:
        if self.job:
            self.job.cancel()
            self.job.join(10)
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.root and self.lock_held:
            preflight.release_lock(self.root)
        self.lock_held = False

    def shutdown(self) -> None:
        with self.mutex:
            self._release()

    def _invalidate(self) -> None:
        self._counts = (0.0, None)

    def offline_reason(self) -> str | None:
        """루트를 고정한 뒤 하드가 빠졌으면(루트 폴더나 DB 파일이 없음) 안내 문구, 아니면 None."""
        if self.root is None:
            return None
        if os.path.isdir(self.root) and (self.db is None or os.path.isfile(self.db.path)):
            return None
        return OFFLINE_MSG.format(root=self.root)

    def need_root(self) -> str:
        """루트가 정해져 있고 연결돼 있어야 함(DB 는 없어도 됨)."""
        if self.root is None:
            raise ApiError(409, "no_root", "먼저 정리할 폴더(루트)를 고르세요")
        off = self.offline_reason()
        if off:
            raise ApiError(503, "root_offline", off)
        return self.root

    def need_db(self):
        self.need_root()
        if self.db is None:
            raise ApiError(409, "not_analyzed", "아직 분석하지 않은 폴더입니다, 시작 탭에서 분석을 먼저 하세요")
        return self.db

    def analyzed(self) -> bool:
        """이 루트를 분석한 적이 있나(DB 의 analyzed_at, 옛 DB 는 사진이 하나라도 있으면)."""
        db = self.db
        if db is None or self.offline_reason():
            return False
        try:
            if db.get_meta("analyzed_at"):
                return True
            return db.conn().execute("SELECT 1 FROM items LIMIT 1").fetchone() is not None
        except sqlite3.Error:
            return False

    def scope_obj(self) -> Scope:
        return Scope(self.scope)

    # ------------------------------------------------------------ 상태
    def counts(self) -> dict:
        t, val = self._counts
        if val is not None and time.monotonic() - t < COUNTS_TTL:
            return val
        out = {"items": 0, "candidates": 0, "decided_drop": 0, "faces": 0, "persons": 0}
        db = self.db
        if db is not None and self.offline_reason() is None:
            sc = self.scope_obj()
            c = db.conn()
            moved = {r[0] for r in c.execute(MOVED_IDS_SQL)}
            out["items"] = sum(1 for r in c.execute("SELECT rel FROM items WHERE gone=0") if sc.covers_file(r["rel"]))
            out["candidates"] = candidates.count_candidates(db, sc)["candidates"]
            out["decided_drop"] = sum(1 for r in c.execute(
                "SELECT d.item_id, i.rel FROM decisions d JOIN items i ON i.id=d.item_id "
                "WHERE d.state='drop' AND i.gone=0") if r["item_id"] not in moved and sc.covers_file(r["rel"]))
            out["faces"] = c.execute("SELECT COUNT(*) FROM faces").fetchone()[0]
            out["persons"] = c.execute("SELECT COUNT(*) FROM persons").fetchone()[0]
        self._counts = (time.monotonic(), out)
        return out

    def model_ready(self) -> bool:
        f = load_faces()
        if f is None:
            return False
        try:
            return bool(f.model_ready(self.app_root))
        except Exception:                               # noqa: BLE001
            return False

    def state(self) -> dict:
        job = self.job.snapshot() if self.job else {"step": None, "done": 0, "total": 0, "running": False,
                                                    "error": None, "folder": None}
        off = self.offline_reason()
        try:
            counts = self.counts()
        except (sqlite3.Error, OSError):                # 재연결 직후 DB 가 잠깐 안 읽혀도 상태(=배너)는 갱신(F6 M4)
            self._counts = (0.0, None)
            counts = {"items": 0, "candidates": 0, "decided_drop": 0, "faces": 0, "persons": 0}
        return {"root": self.root, "last_root": self.last_root(), "scope": list(self.scope),
                "preflight": self.preflight, "job": job, "has_db": self.db is not None,
                "analyzed": self.analyzed(),
                "offline": off, "counts": counts, "model_ready": self.model_ready(),
                "can_quit": self.on_quit is not None,
                "features": {"moves": load_moves() is not None, "faces": load_faces() is not None}}

    # ------------------------------------------------------------ 폴더 목록
    def dirs(self, path: str) -> dict:
        if self.root is None or path.startswith("/"):
            p = path or config.VOLUMES_PREFIX
            if not p.startswith("/"):
                raise ApiError(400, "outside_volumes", "루트를 고르기 전에는 /Volumes 아래 절대경로만 볼 수 있습니다")
            norm = os.path.normpath(p)
            real = os.path.realpath(norm)
            vol = config.VOLUMES_PREFIX
            if not (_under(norm, vol) and _under(real, vol)):
                raise ApiError(400, "outside_volumes", "/Volumes 아래만 볼 수 있습니다")
            if not os.path.isdir(real):
                raise ApiError(404, "not_found", "폴더가 없습니다")
            out = []
            for name in _subdirs(real):
                if name in (config.ORGANIZER_DIRNAME, config.TRASH_DIRNAME):
                    continue
                full = os.path.join(norm, name)
                if _under(os.path.realpath(full), vol):
                    out.append({"name": name, "path": full})
            parent = None if norm == vol else os.path.dirname(norm)
            return {"path": norm, "parent": parent, "dirs": out}
        # 루트 고정 뒤: 상대경로는 루트 기준
        self.need_root()
        rel = _safe_rel(path)
        target = os.path.join(self.root, rel) if rel else self.root
        real = os.path.realpath(target)
        if not _under(real, os.path.realpath(self.root)) or not os.path.isdir(real):
            raise ApiError(404, "not_found", "폴더가 없습니다")
        names = [n for n in _subdirs(real) if not is_excluded_dir(n)]
        parent = None if not rel else (os.path.dirname(rel) or "")
        return {"path": rel, "parent": parent,
                "dirs": [{"name": n, "path": f"{rel}/{n}" if rel else n} for n in names]}

    def set_scope(self, include) -> dict:
        if not isinstance(include, list) or not all(isinstance(x, str) for x in include):
            raise ApiError(400, "bad_scope", "include 는 폴더 이름 목록이어야 합니다")
        self.need_root()
        db = self.db                                    # 아직 없으면 범위는 메모리에만 — [분석 시작] 때 DB 에 저장(F6)
        clean = []
        for x in include:
            rel = _safe_rel(x)
            if not rel or not os.path.isdir(os.path.join(self.root, rel)):
                raise ApiError(400, "bad_scope", f"루트 아래 폴더가 아닙니다: {x}")
            clean.append(rel)
        with self.mutex:
            if self.job and self.job.running():
                raise ApiError(409, "job_running", "분석 중에는 범위를 바꿀 수 없습니다, 먼저 멈추세요")
            self.scope = clean
            if db is not None:
                db.set_meta("scope", json.dumps(clean, ensure_ascii=False))
            self._invalidate()
        return {"scope": clean}

    # ------------------------------------------------------------ 후보
    def _no_bulk(self, iid: int, detail: dict, reason: str | None = None) -> bool:
        if detail.get("info") or detail.get("named") or detail.get("info_only_here"):
            return True
        if reason != "dup" and self.db.conn().execute(   # F13: 완전중복은 "이 사본에만"(info_only_here)일 때만 위에서 막힌다
                "SELECT 1 FROM companions WHERE item_id=? AND role IN ('raw','edit','live') LIMIT 1",
                (iid,)).fetchone():
            return True
        return candidates.has_named_face(self.db, iid)

    def _item_out(self, e: dict, for_reason: str | None = None) -> dict:
        rs = []
        no_bulk = False
        for r in e.get("reasons", []):
            det = r.get("detail") or {}
            if self._no_bulk(e["id"], det, r["reason"]):
                no_bulk = True
            rs.append({"reason": r["reason"], "score": r["score"], "detail": detail_text(r["reason"], det),
                       "info": det, "sure": bool(r.get("sure"))})
        if not rs and self.db is not None:
            no_bulk = candidates.has_named_face(self.db, e["id"])
        return {"id": e["id"], "thumb": f"/thumb/{e['id']}?s={config.THUMB_SMALL_EDGE}", "rel": e["rel"],
                "size": e.get("size"), "reasons": rs, "score": e.get("score"),
                "decision": UI_STATE.get(e.get("decision"), "none"), "protected": bool(e.get("protected")),
                "no_bulk": no_bulk or bool(e.get("protected")), "group_id": e.get("group_id"),
                "is_best": bool(e.get("is_best"))}

    def list_candidates(self, reason: str | None, page: int, sure: bool) -> dict:
        self.need_root()
        if self.db is None:                              # 아직 분석 전(F6: DB 없음) → 빈 목록
            if reason and reason not in config.CANDIDATE_REASONS:
                raise ApiError(400, "bad_reason", f"모르는 이유: {reason}")
            return {"reason": reason or config.CANDIDATE_REASONS[0], "page": 1, "pages": 1, "total": 0,
                    "score_range": None, "sure": False, "items": [],
                    "reasons": [{"reason": k, "count": 0} for k in config.CANDIDATE_REASONS]}
        db = self.need_db()
        sc = self.scope_obj()
        if not reason:
            first = candidates.list_candidates(db, sc, None, 1, sure)
            reason = next((r["reason"] for r in first["reasons"] if r["count"]), config.CANDIDATE_REASONS[0])
        if reason not in config.CANDIDATE_REASONS:
            raise ApiError(400, "bad_reason", f"모르는 이유: {reason}")
        d = candidates.list_candidates(db, sc, reason, page, sure)
        items = [self._item_out(e) for e in d["items"]]
        scores = [e["score"] or 0.0 for e in d["items"]]
        page_sure = bool(items) and (reason == "dup" or (reason == "screenshot"
                                                         and min(scores) >= config.SCREENSHOT_SURE))
        counts = {r["reason"]: r["count"] for r in d["reasons"]}
        return {"reason": reason, "reasons": [{"reason": k, "count": counts.get(k, 0)} for k in config.CANDIDATE_REASONS],
                "page": d["page"], "pages": d["pages"], "total": d["total"], "score_range": d["score_range"],
                "sure": page_sure, "items": items}

    def group(self, gid: int) -> dict:
        db = self.need_db()
        g = candidates.get_group(db, gid)
        if g is None:
            raise ApiError(404, "not_found", "묶음이 없습니다")
        sc = self.scope_obj()
        moved = _moved(db)
        members = []
        for m in g["members"]:
            if m["id"] in moved or not sc.covers_file(m["rel"]):
                continue
            m = dict(m, group_id=g["id"])
            members.append(self._item_out(m))
        return {"id": g["id"], "kind": g["kind"], "best": g["best"], "members": members}

    # ------------------------------------------------------------ 결정
    def _decidable(self, ids) -> list:
        if not isinstance(ids, list) or not ids or len(ids) > MAX_DECIDE_IDS:
            raise ApiError(400, "bad_ids", f"ids 는 1~{MAX_DECIDE_IDS}개 숫자 목록이어야 합니다")
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ApiError(400, "bad_ids", "ids 는 숫자여야 합니다")
        db = self.need_db()
        c = db.conn()
        moved = _moved(db)
        sc = self.scope_obj()
        rows = []
        for i in dict.fromkeys(ids):
            r = c.execute("SELECT * FROM items WHERE id=?", (i,)).fetchone()
            if r is None or r["gone"] or i in moved or not sc.covers_file(r["rel"]):
                continue
            rows.append(r)
        return rows

    def _bulk_reason_ok(self, iid: int) -> bool:
        """일괄 버림은 완전중복이거나 확실한 스크린샷(점수 ≥ SCREENSHOT_SURE)만 — 흐림·어두움·비슷한 등은 개별로(F4)."""
        for x in self.db.conn().execute("SELECT reason, score FROM reasons WHERE item_id=?", (iid,)):
            if x["reason"] == "dup":
                return True
            if x["reason"] == "screenshot" and (x["score"] or 0.0) >= config.SCREENSHOT_SURE:
                return True
        return False

    def _bulk_blocked(self, r) -> bool:
        c = self.db.conn()
        if candidates.is_protected(r):
            return True
        if not self._bulk_reason_ok(r["id"]):
            return True
        only_dup = True                                  # F13: 이유가 전부 완전중복이면 동반 일괄 제외는 "이 사본에만"(info_only_here)로
        for x in c.execute("SELECT reason, detail FROM reasons WHERE item_id=?", (r["id"],)):
            if x["reason"] != "dup":
                only_dup = False
            try:
                det = json.loads(x["detail"]) if x["detail"] else {}
            except ValueError:
                det = {}
            if det.get("info") or det.get("named") or det.get("info_only_here"):
                return True
        if r["has_xmp"]:
            if candidates.xmp_info(self.db, self.root, r["id"])["any"]:
                return True
        # F10·F12: RAW·편집본·라이브가 딸린 사본은 일괄·제안대로에서 뺀다(하나씩 고르게)
        if not only_dup and c.execute("SELECT 1 FROM companions WHERE item_id=? AND role IN ('raw','edit','live') LIMIT 1",
                                      (r["id"],)).fetchone():
            return True
        return candidates.has_named_face(self.db, r["id"])

    def decide(self, ids, state, bulk: bool = False) -> dict:
        if state not in DB_STATE:
            raise ApiError(400, "bad_state", "state 는 none·drop·keep 중 하나")
        if bulk and state != "drop":
            raise ApiError(400, "bad_bulk", "일괄은 버림만 됩니다")
        with self.mutex:
            rows = self._decidable(ids)
            db = self.db
            changed = []
            skipped = []
            for r in rows:
                if bulk:
                    if db.get_decision(r["id"]) != "undecided" or self._bulk_blocked(r):
                        skipped.append(r["id"])
                        continue
                size = mtime = None
                if state == "drop":
                    if candidates.is_protected(r):
                        skipped.append(r["id"])
                        continue
                    try:
                        st = os.stat(os.path.join(self.root, r["rel"]))
                    except OSError:
                        skipped.append(r["id"])
                        continue
                    size, mtime = st.st_size, st.st_mtime_ns
                db.set_decision(r["id"], DB_STATE[state], size, mtime)
                changed.append(r["id"])
            self._invalidate()
        return {"updated": len(changed), "ids": changed, "skipped": skipped, "state": state}

    def decide_group(self, gid) -> dict:
        if not isinstance(gid, int) or isinstance(gid, bool):
            raise ApiError(400, "bad_group", "group_id 는 숫자여야 합니다")
        db = self.need_db()
        g = db.conn().execute("SELECT id, kind, best FROM groups WHERE id=?", (gid,)).fetchone()
        if g is None:
            raise ApiError(404, "not_found", "묶음이 없습니다")
        if g["kind"] != "dup":
            raise ApiError(400, "not_dup", "완전중복 묶음만 제안대로 할 수 있습니다")
        if g["best"] is None:
            raise ApiError(400, "no_best", "이 묶음엔 남길 대표가 정해지지 않았습니다, 다시 분석하거나 하나씩 고르세요")
        mem = [r["item_id"] for r in db.conn().execute(
            "SELECT item_id FROM group_members WHERE group_id=? ORDER BY item_id", (gid,))]
        targets = [i for i in mem if i != g["best"]]
        if not targets:
            return {"updated": 0, "ids": [], "skipped": []}
        return self.decide(targets, "drop", bulk=True)

    # ------------------------------------------------------------ 바구니 · 이동
    def basket(self) -> dict:
        mv = _need(load_moves(), "이동")
        self.need_root()
        if self.db is None:
            return {"count": 0, "bytes": 0, "companions": 0, "named_faces": 0, "protected_skipped": 0,
                    "gone_skipped": 0, "edited_count": 0, "raw_count": 0, "info_only_here_count": 0, "confirm_token": "",
                    "all_members_dropped_groups": 0, "group_blocked": 0, "preview": [], "reason_counts": {}}
        db = self.need_db()
        with self.mutex:
            b = mv.basket_summary(db, self.root, self.scope)
        ng, blocked = all_dropped(db, self.scope_obj())
        b["all_members_dropped_groups"] = ng
        # 묶음 가드(moves)가 거부할 장수 — 확인창 버튼 장수를 실제로 옮길 장수에 맞춘다(추정: 이동 때 다시 판정)
        ids = b.get("ids") or []
        b["group_blocked"] = len(set(ids) & blocked)
        # 확인창: 옮길 사진 썸네일 줄(최대 CONFIRM_THUMBS) + 이유별 장수(다른 탭의 버림이 섞였는지 화면이 판단, F6)
        c = db.conn()
        b["preview"] = []
        for iid in ids[:config.CONFIRM_THUMBS]:
            r = c.execute("SELECT rel FROM items WHERE id=?", (iid,)).fetchone()
            if r is not None:
                b["preview"].append({"id": iid, "rel": r["rel"], "thumb": f"/thumb/{iid}?s={config.THUMB_SMALL_EDGE}"})
        rc: dict[str, int] = {}
        if ids:
            idset = set(ids)
            with_reason: set[int] = set()
            idl = list(idset)
            for k in range(0, len(idl), 500):          # 바구니 item_id 로만 조회(SQLite 변수 한도 때문에 500개씩)
                part = idl[k:k + 500]
                q = ",".join("?" * len(part))
                for r in c.execute(f"SELECT item_id, reason FROM reasons WHERE item_id IN ({q})", part):
                    rc[r["reason"]] = rc.get(r["reason"], 0) + 1
                    with_reason.add(r["item_id"])
            rc["_none"] = len(idset - with_reason)
        b["reason_counts"] = rc
        b.pop("ids", None)
        return b

    def analyzing(self) -> bool:
        """분석 작업이 도는 중인가(모델 받기는 파일을 안 건드리니 제외)."""
        return bool(self.job and self.job.running() and self.job.snapshot().get("kind") == "analyze")

    def _no_analysis(self, what: str) -> None:
        """F14: 분석 중엔 파일을 옮기거나 xmp 를 쓰지 않는다(분석이 같은 파일을 읽는 중). mutex 안에서 부른다."""
        if self.analyzing():
            raise ApiError(409, "job_running", f"분석이 끝난 뒤에 {what} 수 있어요")

    def move(self, token) -> dict:
        mv = _need(load_moves(), "이동")
        db = self.need_db()
        if not isinstance(token, str) or not token:
            raise ApiError(400, "no_token", "confirm_token 이 필요합니다")
        with self.mutex:
            self._no_analysis("옮길")
            try:
                res = mv.move_batch(db, self.root, token)
            except mv.MoveRejected as e:
                raise ApiError(409, e.code, e.message) from None
            # 원본이 사라져 건너뛴 항목은 gone=1 — 바구니·후보에서 빠진다(F6 H2). 루트가 살아 있을 때만(하드 분리와 구분).
            gone = []
            if os.path.isdir(self.root):
                for x in res.skipped:
                    if x.get("reason") == "missing" and not os.path.lexists(os.path.join(self.root, x.get("rel") or "")):
                        gone.append(x["item_id"])
            if gone:
                with db.transaction() as tx:
                    tx.executemany("UPDATE items SET gone=1 WHERE id=?", [(i,) for i in gone])
            self._invalidate()
        out = res.to_dict()
        out["skip_groups"] = skip_groups(out.get("skipped") or [])
        return out

    def history_move(self, batch: str) -> dict:
        """이동 묶음 하나의 파일 목록(F6 H3): 사진마다 원래 자리(rel)·동반 파일 수·상태."""
        if not isinstance(batch, str) or not batch:
            raise ApiError(400, "bad_batch", "batch 가 필요합니다")
        self.need_root()
        if self.db is None:
            raise ApiError(404, "not_found", "이동 묶음이 없습니다")
        db = self.need_db()
        per: dict[int, dict] = {}
        for r in db.conn().execute("SELECT m.item_id, m.src, m.state, i.rel FROM moves m "
                                   "LEFT JOIN items i ON i.id=m.item_id WHERE m.batch=? ORDER BY m.id", (batch,)):
            e = per.setdefault(r["item_id"], {"item_id": r["item_id"], "rel": None, "files": 0, "state": r["state"]})
            e["files"] += 1
            if e["rel"] is None or r["src"] == r["rel"]:
                e["rel"] = r["src"]
        if not per:
            raise ApiError(404, "not_found", "이동 묶음이 없습니다")
        items = sorted(per.values(), key=lambda x: x["rel"] or "")
        return {"batch": batch, "items": items}

    def item_detail(self, iid: int) -> dict:
        """크게 보기(루페)용 상세(F6 M2): 파일명·크기·해상도·촬영일·별점·xmp 정보."""
        r = self._item(iid)
        info = {"named": False, "gps": False, "keywords": False, "any": False}
        if r["has_xmp"]:
            try:
                info = candidates.xmp_info(self.db, self.root, iid)
            except Exception:                           # noqa: BLE001 — 읽기 실패면 정보 없음으로
                pass
        return {"id": iid, "rel": r["rel"], "size": r["size"], "w": r["w"], "h": r["h"],
                "taken_at": r["taken_at"], "rating": r["rating"], "has_xmp": bool(r["has_xmp"]),
                "xmp": info, "gone": bool(r["gone"])}

    def undo_move(self, batch) -> dict:
        mv = _need(load_moves(), "이동")
        db = self.need_db()
        if not isinstance(batch, str) or not batch:
            raise ApiError(400, "bad_batch", "batch 가 필요합니다")
        with self.mutex:
            self._no_analysis("되돌릴")
            if not db.conn().execute("SELECT 1 FROM moves WHERE batch=? AND state='done' LIMIT 1",
                                     (batch,)).fetchone():
                raise ApiError(400, "not_undoable", "되돌릴 수 없는 묶음입니다")
            res = mv.undo_batch(db, self.root, batch)
            self._invalidate()
        return res.to_dict()

    # ------------------------------------------------------------ 기록
    def history(self) -> dict:
        self.need_root()
        if self.db is None:
            return {"moves": [], "xmp": [], "reconcile": [], "conflicts": []}
        db = self.need_db()
        c = db.conn()
        moves_out = []
        per: dict[str, dict] = {}
        for r in c.execute("SELECT m.batch, m.item_id, m.src, m.state, m.at, i.rel, i.size FROM moves m "
                           "LEFT JOIN items i ON i.id=m.item_id ORDER BY m.id"):
            b = per.setdefault(r["batch"], {"batch": r["batch"], "at": 0, "items": {}, "states": set()})
            b["at"] = max(b["at"], r["at"] or 0)
            b["states"].add(r["state"])
            if r["src"] == r["rel"] or r["item_id"] not in b["items"]:
                b["items"][r["item_id"]] = r["size"] or 0
        for b in sorted(per.values(), key=lambda x: -x["at"]):
            st = b["states"]
            state = ("done" if st == {"done"} else "undone" if st == {"undone"} else
                     "intent" if "intent" in st else "partial")
            moves_out.append({"batch": b["batch"], "at": _iso(b["at"]), "count": len(b["items"]),
                              "bytes": _batch_bytes(self.root, b["batch"]) or sum(b["items"].values()),
                              "state": state})
        xmp_out = []
        conflicts = []
        for r in c.execute("SELECT batch, at, state FROM xmp_batches ORDER BY at DESC"):
            w = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(created),0) AS cr FROM xmp_writes WHERE batch=?",
                          (r["batch"],)).fetchone()
            cf = []
            try:
                cf = json.loads(db.get_meta(f"xmp_conflicts:{r['batch']}") or "[]")
            except ValueError:
                cf = []
            conflicts += [dict(x, batch=r["batch"]) for x in cf]
            xmp_out.append({"batch": r["batch"], "at": _iso(r["at"]), "written": w["n"], "created": w["cr"],
                            "conflicts": len(cf), "state": "undone" if r["state"] == "undone" else r["state"]})
        rec = []
        for r in self.reconcile:
            files = r.get("files") or []
            rel = files[0].get("src") if files else ""
            text = r.get("message", "")
            if r.get("count"):
                text = f"{text} ({r['count']}개)"
            rec.append({"batch": r.get("batch"), "rel": rel or "", "kind": r.get("kind"), "text": text,
                        "level": r.get("level")})
        return {"moves": moves_out, "xmp": xmp_out, "reconcile": rec, "conflicts": conflicts}

    # ------------------------------------------------------------ 이미지
    def _item(self, iid: int):
        self.need_root()
        if self.db is None:
            raise ApiError(404, "not_found", "사진이 없습니다")
        db = self.need_db()
        r = db.conn().execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
        if r is None:
            raise ApiError(404, "not_found", "사진이 없습니다")
        return r

    def thumb(self, iid: int, size: str | None) -> bytes:
        from .thumbs import make_small, thumb_path
        self._item(iid)
        if size == str(config.THUMB_SMALL_EDGE):
            data = make_small(self.root, iid)
        else:
            p = thumb_path(self.root, iid)
            data = p.read_bytes() if p.is_file() else None
        if data is None:
            raise ApiError(404, "no_thumb", "썸네일이 아직 없습니다")
        return data

    def photo(self, iid: int) -> bytes:
        from .thumbs import decode_thumb, thumb_path
        r = self._item(iid)
        src = os.path.join(self.root, r["rel"])
        if r["kind"] == "photo" and not r["gone"] and os.path.isfile(src):
            try:
                im = decode_thumb(src, PHOTO_EDGE)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=88)
                return buf.getvalue()
            except Exception:                           # noqa: BLE001 — 디코딩 실패면 썸네일로
                pass
        p = thumb_path(self.root, iid)
        if p.is_file():
            return p.read_bytes()
        raise ApiError(404, "no_photo", "사진을 읽을 수 없습니다")

    # ------------------------------------------------------------ 사람 (T4)
    def faces_mod(self):
        return _need(load_faces(), "얼굴")

    def people(self) -> dict:
        """faces.people_summary + 화면용 덧붙임: model_ready, license_lines(모델 받기 옆 원문 두 줄),
        unknown_faces(묶음 없는 미배정·뺀 얼굴, 최대 PEOPLE_UNKNOWN_MAX — 모르는 얼굴 보기), faces_total."""
        f = self.faces_mod()
        self.need_root()
        if self.db is None:
            return {"persons": [], "clusters": [], "suggestions": [], "model_ready": self.model_ready(),
                    "license_lines": list(getattr(f, "LICENSE_LINES", ())), "unknown_faces": [], "faces_total": 0}
        db = self.need_db()
        out = f.people_summary(db, self.scope)
        out["model_ready"] = self.model_ready()
        out["license_lines"] = list(getattr(f, "LICENSE_LINES", ()))
        scope = Scope(list(self.scope)) if self.scope is not None else None
        ids = set(scope_item_ids(db, scope)) if scope is not None else None
        unk, total = [], 0
        for r in db.conn().execute(
                "SELECT f.id, f.item_id, f.state, f.cluster FROM faces f JOIN items i ON i.id=f.item_id "
                "WHERE i.gone=0 ORDER BY f.id"):
            if ids is not None and r["item_id"] not in ids:
                continue
            total += 1
            if ((r["state"] == "unknown" and r["cluster"] is None) or r["state"] == "rejected") \
                    and len(unk) < PEOPLE_UNKNOWN_MAX:
                unk.append({"face_id": r["id"], "item_id": r["item_id"]})
        out["unknown_faces"] = unk
        out["faces_total"] = total
        return out

    def xmp_write(self) -> dict:
        f = self.faces_mod()
        db = self.need_db()
        with self.mutex:
            self._no_analysis("기록할")
            res = f.xmp_write_batch(db, self.root, self.scope)
        cf = [{"rel": x.get("rel"), "xmp_name": x.get("existing_name"), "app_name": x.get("name")}
              for x in res.get("conflicts", [])]
        if res.get("batch"):
            db.set_meta(f"xmp_conflicts:{res['batch']}", json.dumps(cf, ensure_ascii=False))
        return res


# ====================================================================== 보조


SKIP_TEXT = {
    "missing": "파일 없음", "changed": "결정한 뒤 파일이 바뀜(미결정으로 되돌림)", "protected_rating5": "★5 보호",
    "protected_xmp": "xmp 읽기 실패로 보호", "other_volume": "다른 볼륨에 있음",
    "group_all_dropped": "묶음 전원 버림, 남는 사진이 없음", "keeper_missing": "묶음의 남는 사진을 확인 못 함",
    "move_failed": "옮기기 실패",
}


def skip_groups(skipped: list[dict]) -> list[dict]:
    """옮기기 결과의 건너뜀을 사유별로: [{reason, text, count, names(최대 MOVE_SKIP_SHOW), more}] (F6 H2)."""
    by: dict[str, list[str]] = {}
    for x in skipped:
        by.setdefault(x.get("reason") or "move_failed", []).append(os.path.basename(x.get("rel") or ""))
    out = []
    left = config.MOVE_SKIP_SHOW
    for reason, names in by.items():
        shown = names[:max(0, left)]
        left -= len(shown)
        out.append({"reason": reason, "text": SKIP_TEXT.get(reason, reason), "count": len(names),
                    "names": shown, "more": len(names) - len(shown)})
    return out


def _err_code(text: str) -> str:
    if "파일시스템" in text:
        return "filesystem"
    if "쓰기" in text:
        return "read_only"
    if "여유 공간" in text:
        return "disk_full"
    if "실행 중" in text:
        return "locked"
    return "preflight"


def _under(p: str, base: str) -> bool:
    return p == base or p.startswith(base.rstrip("/") + "/")


def _subdirs(path: str) -> list[str]:
    out = []
    try:
        for e in os.scandir(path):
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir():
                    out.append(nfc(e.name))
            except OSError:
                continue
    except OSError:
        return []
    return sorted(out)


def _safe_rel(path: str) -> str:
    """루트 기준 상대경로 정리 — 절대경로·`..`·숨김은 거부."""
    if not isinstance(path, str):
        raise ApiError(400, "bad_path", "경로가 문자열이 아닙니다")
    p = nfc(path).strip()
    if p in ("", "."):
        return ""
    if p.startswith("/") or "\x00" in p:
        raise ApiError(400, "bad_path", "상대경로만 됩니다")
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if any(x == ".." or x.startswith(".") for x in parts):
        raise ApiError(400, "bad_path", "허용되지 않는 경로")
    return "/".join(parts)


def _moved(db) -> set[int]:
    return {r[0] for r in db.conn().execute(MOVED_IDS_SQL)}


def all_dropped_groups(db, scope: Scope | None = None) -> int:
    """완전중복·연사 묶음 중 구성원 전원이 버림(또는 이미 옮김)인 묶음 수 — 확인창 경고 줄(이동은 moves 가 거부)."""
    return all_dropped(db, scope)[0]


def all_dropped(db, scope: Scope | None = None) -> tuple[int, set[int]]:
    """(전원 버림 묶음 수, 그 묶음들에서 아직 안 옮긴 버림 항목 id).
    scope 를 주면 이번 범위 안의 아직 안 옮긴 버림 항목(= 이번 바구니가 옮기려는 것)이 있는 묶음만 센다(F4)."""
    c = db.conn()
    in_scope = None
    if scope is not None:
        in_scope = {r[0] for r in c.execute("SELECT id, rel FROM items WHERE gone=0") if scope.covers_file(r[1])}
    kinds = config.MOVE_GUARD_GROUP_KINDS
    moved = {r[0] for r in c.execute(MOVED_DONE_IDS_SQL)}
    drop = {r[0] for r in c.execute("SELECT item_id FROM decisions WHERE state='drop'")}
    gone = {r[0] for r in c.execute("SELECT id FROM items WHERE gone=1")}
    mem: dict[int, list[int]] = {}
    for r in c.execute(f"SELECT g.id, gm.item_id FROM groups g JOIN group_members gm ON gm.group_id=g.id "
                       f"WHERE g.kind IN ({','.join('?' * len(kinds))})", kinds):
        mem.setdefault(r[0], []).append(r[1])
    n = 0
    blocked: set[int] = set()
    for ids in mem.values():
        live = [i for i in ids if i not in gone]
        pending = [i for i in live if i in drop and i not in moved and (in_scope is None or i in in_scope)]
        if live and all(i in drop or i in moved for i in live) and pending:
            n += 1
            blocked.update(pending)
    return n, blocked


def _batch_bytes(root, batch: str) -> int:
    mv = load_moves()
    if mv is None or root is None:
        return 0
    try:
        man = json.loads(mv.manifest_path(root, batch).read_text("utf-8"))
    except (OSError, ValueError):
        return 0
    return sum(int(f.get("size") or 0) for b in man.get("bundles", []) if b.get("status") in ("done", None)
               for f in b.get("files", []))


def detail_text(reason: str, d: dict) -> str:
    """이유 detail(JSON) → 화면 문구."""
    if not isinstance(d, dict):
        return str(d or "")
    s = ""
    if reason == "dup":
        s = f"같은 파일 {d.get('n', 2)}장 중 사본"
        if d.get("info_only_here"):
            only = d.get("only") if isinstance(d.get("only"), list) else None
            if only:
                lab = {"named": "인물", "gps": "위치", "keywords": "키워드", "raw": "RAW", "edit": "편집본", "live": "라이브 영상"}
                s += " · 이 사본에만 " + "·".join(lab.get(k, str(k)) for k in only)
            else:
                s += " · 이 사본에만 인물/위치 정보"
    elif reason in ("similar", "burst"):
        s = f"{'연사' if reason == 'burst' else '비슷한 사진'} {d.get('n', '')}장 묶음"
        if d.get("ham") is not None:
            s += f" · 차이 {d['ham']}"
    elif reason == "blurry":
        s = f"선명도 {d.get('blur')} (기준 {config.BLUR_VAR_MAX:g} 미만)"
    elif reason == "dark":
        clip = d.get("clip")
        s = f"평균 밝기 {d.get('bright')} · 암부 {round(clip * 100) if isinstance(clip, (int, float)) else '?'}%"
    elif reason == "screenshot":
        s = f"Apple Vision: {d['label']}" if d.get("label") else "파일 이름·화면 비율"
    elif reason == "claude":
        s = "Claude 판단" + (f": {d.get('note')}" if d.get("note") else "")
    if d.get("named") and reason != "dup":
        s += " · 이름 붙은 인물"
    elif d.get("info") and not d.get("info_only_here"):
        s += " · xmp 정보 있음"
    return s


# ====================================================================== HTTP


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "phototidy"
        sys_version = ""

        def log_message(self, fmt, *args):            # 조용히
            pass

        # -------------------------------------------------- 응답
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _err(self, code: int, ecode: str, msg: str):
            self._json(code, {"error": {"code": ecode, "message": msg}})

        # -------------------------------------------------- 검사
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            allowed = {f"127.0.0.1:{app.port}", f"localhost:{app.port}"}
            if host not in allowed:
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin.strip().lower() not in {f"http://{h}" for h in allowed}:
                return False
            return True

        def _token_ok(self) -> bool:
            t = self.headers.get("X-Token") or ""
            return hmac.compare_digest(t.encode(), app.token.encode())

        def _dispatch(self, method: str):
            try:
                if not self._host_ok():
                    return self._err(403, "forbidden", "허용되지 않는 출처입니다")
                u = urlparse(self.path)
                p = unquote(u.path)
                if method == "GET" and p in STATIC:
                    f = WEB / STATIC[p]
                    return self._send(200, f.read_bytes(), CTYPE[f.suffix])
                if not (p.startswith("/api/") or p.startswith("/thumb/") or p.startswith("/photo/")
                        or p.startswith("/face/")):
                    return self._err(404, "not_found", "없는 경로")
                if not self._token_ok():
                    return self._err(401, "token", "토큰이 맞지 않습니다. 터미널에 나온 주소로 다시 여세요.")
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if method == "GET":
                    return self._get(p, q)
                body = self._body()
                return self._post(p, body)
            except ApiError as e:
                return self._err(e.status, e.code, e.message)
            except (ValueError, TypeError) as e:
                return self._err(400, "bad_request", str(e))
            except KeyError as e:
                return self._err(404, "not_found", f"없음: {e}")
            except (sqlite3.Error, OSError) as e:       # 하드가 빠졌으면 500 대신 안내(T10a)
                off = app.offline_reason()
                if off:
                    return self._err(503, "root_offline", off)
                traceback.print_exc()
                return self._err(500, "internal", f"{type(e).__name__}: {e}")
            except Exception as e:                      # noqa: BLE001
                traceback.print_exc()
                return self._err(500, "internal", f"{type(e).__name__}: {e}")
            finally:
                _close_thread_conn(app)

        def _body(self) -> dict:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            if not (raw_len.isascii() and raw_len.isdigit()):                   # 음수·비정수·공백 섞임 → 400 (음수면 read(-1) 이 EOF 까지 막힘)
                raise ApiError(400, "bad_length", "Content-Length 가 올바르지 않습니다")
            n = int(raw_len)
            if n > MAX_BODY:
                raise ApiError(413, "too_large", "요청이 너무 큽니다")
            raw = self.rfile.read(n) if n else b""
            if not raw:
                return {}
            try:
                d = json.loads(raw)
            except ValueError:
                raise ApiError(400, "bad_json", "JSON 이 아닙니다") from None
            if not isinstance(d, dict):
                raise ApiError(400, "bad_json", "JSON 객체가 필요합니다")
            return d

        # -------------------------------------------------- GET
        def _get(self, p: str, q: dict):
            if p == "/api/state":
                return self._json(200, app.state())
            if p == "/api/dirs":
                return self._json(200, app.dirs(q.get("path", "")))
            if p == "/api/candidates":
                page = int(q.get("page") or 1)
                sure = q.get("sure") in ("1", "true", "yes")
                return self._json(200, app.list_candidates(q.get("reason") or None, page, sure))
            if p.startswith("/api/groups/"):
                return self._json(200, app.group(_int_tail(p)))
            if p == "/api/basket":
                return self._json(200, app.basket())
            if p == "/api/history":
                return self._json(200, app.history())
            if p.startswith("/api/history/move/"):
                return self._json(200, app.history_move(p[len("/api/history/move/"):]))
            if p.startswith("/api/items/"):
                return self._json(200, app.item_detail(_int_tail(p)))
            if p == "/api/people":
                return self._json(200, app.people())
            if p == "/api/xmp/preview":
                f = app.faces_mod()
                app.need_root()
                if app.db is None:                      # 분석 전: 기록할 이름 없음
                    return self._json(200, {"photos": 0, "persons": [], "suggest_confirmed": 0, "cluster_named": 0})
                return self._json(200, f.xmp_preview(app.need_db(), app.scope))
            if p.startswith("/thumb/"):
                return self._send(200, app.thumb(_int_tail(p), q.get("s")), "image/jpeg")
            if p.startswith("/photo/"):
                return self._send(200, app.photo(_int_tail(p)), "image/jpeg")
            if p.startswith("/face/"):
                f = app.faces_mod()
                if app.db is None:
                    app.need_root()
                    raise ApiError(404, "not_found", "얼굴이 없습니다")
                return self._send(200, f.face_crop(app.need_db(), app.root, _int_tail(p)), "image/jpeg")
            return self._err(404, "not_found", "없는 경로")

        # -------------------------------------------------- POST
        def _post(self, p: str, b: dict):
            if p == "/api/root":
                return self._json(200, app.set_root(b.get("path"), confirm=bool(b.get("confirm"))))
            if p == "/api/scope":
                return self._json(200, app.set_scope(b.get("include")))
            if p == "/api/analyze":
                app.need_root()
                if not app.preflight or not app.preflight.get("writable"):
                    raise ApiError(409, "not_writable", "이 루트에는 쓸 수 없어 분석을 시작할 수 없습니다")
                if not app.scope:
                    raise ApiError(400, "no_scope", "범위를 하나 이상 고르세요")
                app.ensure_db()
                steps = b.get("steps")
                if steps is not None and not (isinstance(steps, list) and all(isinstance(s, str) for s in steps)):
                    raise ApiError(400, "bad_steps", "steps 는 단계 이름 목록")
                with app.mutex:                          # 옮기기·xmp 쓰기 도중엔 시작하지 않게(F14)
                    started = app.job.start(steps)
                if not started:
                    raise ApiError(409, "job_running", "이미 작업 중입니다")
                return self._json(200, {"job": app.job.snapshot()})
            if p == "/api/cancel":
                if app.job:
                    app.job.cancel()
                return self._json(200, {"job": app.job.snapshot() if app.job else None})
            if p == "/api/quit":
                # 화면의 "끝내기" — 터미널 없이 켠 앱을 끄고 LOCK·DB 를 닫아 하드를 뺄 수 있게 한다.
                if app.job and app.job.running():
                    raise ApiError(409, "job_running", "분석 중에는 끌 수 없어요. 먼저 분석을 멈추세요")
                if app.on_quit is None:
                    raise ApiError(409, "no_quit", "이 실행 방식에서는 화면에서 끌 수 없어요")
                with app.mutex:                          # 옮기기·xmp 쓰기가 끝난 뒤에 끈다
                    threading.Timer(0.3, app.on_quit).start()
                return self._json(200, {"ok": True})
            if p == "/api/decide":
                return self._json(200, app.decide(b.get("ids"), b.get("state"), bool(b.get("bulk"))))
            if p == "/api/decide-group":
                return self._json(200, app.decide_group(b.get("group_id")))
            if p == "/api/move":
                return self._json(200, app.move(b.get("confirm_token")))
            if p == "/api/undo-move":
                return self._json(200, app.undo_move(b.get("batch")))
            if p == "/api/model/download":
                app.faces_mod()
                app.need_root()
                with app.mutex:
                    if app.job is None:                 # 분석 전(DB 없음): 모델은 앱 폴더에 받으니 DB 없이 작업만
                        app.job = JobRunner(None, app.root, lambda: list(app.scope), app._invalidate, app.app_root)
                if not app.job.start_model_download():
                    raise ApiError(409, "job_running", "다른 작업이 진행 중입니다")
                return self._json(200, {"started": True})
            if p == "/api/person":
                return self._json(200, app.faces_mod().create_person(app.need_db(), b.get("name") or ""))
            if p == "/api/faces/assign":
                return self._json(200, app.faces_mod().assign(app.need_db(), b.get("face_ids") or [],
                                                             b.get("person_id")))
            if p == "/api/faces/reject":
                return self._json(200, app.faces_mod().reject(app.need_db(), b.get("face_ids") or [],
                                                             b.get("person_id")))
            if p == "/api/faces/remove":
                return self._json(200, app.faces_mod().remove_from_cluster(app.need_db(), b.get("face_ids") or []))
            if p == "/api/xmp/write":
                return self._json(200, app.xmp_write())
            if p == "/api/xmp/undo":
                f = app.faces_mod()
                with app.mutex:
                    app._no_analysis("되돌릴")
                    return self._json(200, f.xmp_undo_batch(app.need_db(), app.root, b.get("batch") or ""))
            return self._err(404, "not_found", "없는 경로")

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._err(405, "method", "허용되지 않는 메서드")

        do_DELETE = do_PATCH = do_PUT

    return Handler


def _int_tail(p: str) -> int:
    tail = p.rstrip("/").rsplit("/", 1)[-1]
    if not tail.isdigit():
        raise ApiError(400, "bad_id", "id 는 숫자여야 합니다")
    return int(tail)


def _close_thread_conn(app: App) -> None:
    """요청 스레드마다 생긴 SQLite 연결을 닫는다(ThreadingHTTPServer 는 요청마다 새 스레드)."""
    db = app.db
    if db is None:
        return
    c = getattr(db._local, "c", None)
    if c is not None:
        try:
            c.close()
        except Exception:                               # noqa: BLE001
            pass
        db._local.c = None
        with db._all_lock:
            try:
                db._all.remove(c)
            except ValueError:
                pass


class Server:
    """App + ThreadingHTTPServer. port=0 이면 빈 포트."""

    def __init__(self, port: int = 8765, app: App | None = None, try_next: int = 0):
        self.app = app or App()
        last = None
        for k in range(try_next + 1):
            try:
                self.httpd = ThreadingHTTPServer(("127.0.0.1", port + k if port else 0), make_handler(self.app))
                break
            except OSError as e:
                last = e
        else:
            raise last
        self.httpd.daemon_threads = True
        self.app.port = self.httpd.server_address[1]
        self.thread: threading.Thread | None = None
        self.serving = False

    @property
    def port(self) -> int:
        return self.app.port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.app.token}"

    def start_background(self) -> None:
        self.serving = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="phototidy-http", daemon=True)
        self.thread.start()

    def serve_forever(self) -> None:
        self.serving = True
        self.httpd.serve_forever()

    def close(self) -> None:
        if self.serving and self.thread is not None:     # serve_forever 가 돈 적 없으면 shutdown 은 영원히 기다림
            try:
                self.httpd.shutdown()
            except Exception:                           # noqa: BLE001
                pass
        self.httpd.server_close()
        self.app.shutdown()
