"""분석 작업(백그라운드 스레드 1개) — 진행률 · 취소 · 이어하기 (명세 §4 jobs · §8 · §12.1 · §13).

순서: ① scan(범위 전체 나열, 가벼움) ② 폴더마다 meta → thumbs → quality (각 단계 200장마다 커밋)
      → 후보 갱신(rebuild_groups_and_reasons) ③ 모든 폴더 뒤 얼굴(모델 있을 때만).
- 이어하기: 끝난 단계는 steps 테이블로 건너뛴다(각 run_* 가 pending 만 처리).
- 파일이 사라지면(FileNotFoundError) 그 항목 gone=1 로 두고 계속.
- Apple Vision(pyobjc)은 quality 단계가 이 작업 스레드에서 순차로 부른다.
- 진행률: {step, done, total, running, error, folder, folders_done, folders_total, candidates_ready}.
  분석 중 done/total 은 범위 장수 기준(폴더 안에서는 meta·thumbs·quality 3단계를 1/3씩 나눠 셈).
"""
from __future__ import annotations

import os
import shutil
import threading
import time
import traceback
from pathlib import Path
from typing import Callable

from . import candidates, config
from .common import cancelled
from .meta import content_id_map
from .scan import Scope, scan_into_db


class LowDiskSpace(Exception):
    """분석 중 루트 볼륨 여유 공간 부족(F8)."""

APP_ROOT = Path(__file__).resolve().parent.parent      # 워크트리 (.models.nosync 위치)
REBUILD_MIN_INTERVAL = 3.0                              # 폴더가 잘게 많을 때 후보 갱신 최소 간격(초)
STEPS = ("scan", "meta", "thumbs", "quality", "faces")


def load_faces():
    """T4 faces 모듈(없으면 None)."""
    try:
        from . import faces
    except Exception:                                   # noqa: BLE001 — 아직 없거나 의존성 없음
        return None
    return faces


def folders_in_scope(db, scope: Scope) -> list[str]:
    rows = db.conn().execute("SELECT DISTINCT folder, rel FROM items WHERE gone=0 ORDER BY folder, rel")
    seen: dict[str, None] = {}
    for r in rows:
        if r["folder"] not in seen and scope.covers_file(r["rel"]):
            seen[r["folder"]] = None
    return list(seen)


def scope_item_ids(db, scope: Scope) -> list[int]:
    return [r["id"] for r in db.conn().execute("SELECT id, rel FROM items WHERE gone=0 ORDER BY id")
            if scope.covers_file(r["rel"])]


class JobRunner:
    """분석 작업 하나. open_db 는 호출자가 만든 TidyDB 를 같이 쓴다(스레드별 연결)."""

    def __init__(self, db, root, scope_getter: Callable[[], list[str] | None],
                 on_rebuild: Callable[[], None] | None = None, app_root=APP_ROOT):
        self.db = db
        self.root = str(root)
        self.scope_getter = scope_getter
        self.on_rebuild = on_rebuild
        self.app_root = Path(app_root)
        self.cancel_ev = threading.Event()
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.state = {"step": None, "done": 0, "total": 0, "running": False, "error": None, "folder": None,
                      "folders_done": 0, "folders_total": 0, "candidates_ready": False, "kind": None,
                      "warnings": [], "finished": False}

    # ------------------------------------------------------------ 공개
    def snapshot(self) -> dict:
        with self.lock:
            s = dict(self.state)
            s["warnings"] = list(s["warnings"])
            return s

    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, steps: list[str] | None = None) -> bool:
        """분석 시작. 이미 돌고 있으면 False."""
        with self.lock:
            if self.thread and self.thread.is_alive():
                return False
            self.cancel_ev = threading.Event()
            want = [s for s in (steps or STEPS) if s in STEPS] or list(STEPS)
            self.state.update(step="scan", done=0, total=0, running=True, error=None, folder=None,
                              folders_done=0, folders_total=0, kind="analyze", warnings=[], finished=False)
            self.thread = threading.Thread(target=self._run_analyze, args=(want,), name="phototidy-job",
                                           daemon=True)
            self.thread.start()
            return True

    def start_model_download(self) -> bool:
        faces = load_faces()
        if faces is None:
            return False
        with self.lock:
            if self.thread and self.thread.is_alive():
                return False
            self.cancel_ev = threading.Event()
            self.state.update(step="model", done=0, total=0, running=True, error=None, folder=None, kind="model",
                              warnings=[])
            self.thread = threading.Thread(target=self._run_model, args=(faces,), name="phototidy-model",
                                           daemon=True)
            self.thread.start()
            return True

    def cancel(self) -> None:
        self.cancel_ev.set()

    def join(self, timeout: float | None = None) -> None:
        if self.thread:
            self.thread.join(timeout)

    # ------------------------------------------------------------ 내부
    def _set(self, **kw) -> None:
        with self.lock:
            self.state.update(kw)

    def _warn(self, msg: str) -> None:
        with self.lock:
            if msg not in self.state["warnings"]:
                self.state["warnings"].append(msg)

    def _finish(self, error: str | None = None) -> None:
        with self.lock:
            self.state["running"] = False
            self.state["error"] = error
            self.state["folder"] = None
            if error is None and self.state["total"] and not self.cancel_ev.is_set():
                self.state["done"] = self.state["total"]

    def _rebuild(self, scope: Scope) -> None:
        candidates.rebuild_groups_and_reasons(self.db, scope, self.root, cancel=self.cancel_ev)
        self._set(candidates_ready=True)
        if self.on_rebuild:
            self.on_rebuild()

    def _run_model(self, faces) -> None:
        try:
            def prog(d, t):
                self._set(done=int(d // (1024 * 1024)), total=int(max(t, d) // (1024 * 1024)))
            faces.download_model(self.app_root, prog)
            self._finish()
        except Exception as e:                           # noqa: BLE001
            self._finish(f"모델을 받지 못했습니다: {e}")

    def _run_analyze(self, steps: list[str]) -> None:
        try:
            self._analyze(steps)
            # 끝까지 감(F6 M1): 화면 "분석 끝" 띠 + 다음에 열 때 "분석함". F9: running=False(_finish) 보다 먼저 기록해야
            # 폴링이 "끝남"을 본 순간 finished·analyzed_at 이 이미 서 있다.
            if not self.cancel_ev.is_set():
                try:
                    self.db.set_meta("analyzed_at", str(int(time.time())))
                except Exception:                        # noqa: BLE001 — 표시용 기록, 실패해도 분석은 끝남
                    pass
                self._set(finished=True)
            self._finish()
        except LowDiskSpace as e:
            self._finish(str(e))
        except Exception as e:                           # noqa: BLE001
            if not os.path.isdir(self.root):            # 하드가 빠짐(T10a): 원문 예외 대신 안내
                self._finish("하드가 분리되어 분석을 멈췄습니다. 다시 연결한 뒤 '이어 하기'를 누르면 이어집니다.")
                return
            traceback.print_exc()
            self._finish(f"{type(e).__name__}: {e}")
        finally:
            c = getattr(self.db._local, "c", None)      # 작업 스레드 연결 정리
            if c is not None:
                try:
                    c.close()
                except Exception:                        # noqa: BLE001
                    pass
                self.db._local.c = None

    def _analyze(self, steps: list[str]) -> None:
        cancel = self.cancel_ev
        scope = Scope(self.scope_getter())
        # ① 범위 전체 나열
        if "scan" in steps:
            self._set(step="scan", done=0, total=0)

            def sprog(d, t):
                self._set(done=d, total=t)
            summ = scan_into_db(self.db, self.root, scope, content_ids=content_id_map(self.db),
                                progress=sprog, cancel=cancel.is_set)
            for w in summ.warnings[:20]:
                self._warn(w)
        if cancelled(cancel):
            return
        # ② 폴더 단위 meta → thumbs → quality → 후보 갱신
        heavy = [s for s in ("meta", "thumbs", "quality") if s in steps]
        folders = folders_in_scope(self.db, scope)
        total = len(scope_item_ids(self.db, scope))
        self._set(total=total, done=0, folders_total=len(folders), folders_done=0)
        base = 0
        last_rebuild = 0.0
        did_rebuild = False
        for k, folder in enumerate(folders):
            if cancelled(cancel):
                return
            self._check_free_space()
            ids = candidates.folder_item_ids(self.db, folder)
            ids = [i for i in ids if scope.covers_file(self._rel(i))]
            n = len(ids)
            self._set(folder=folder)
            for si, st in enumerate(heavy):
                if cancelled(cancel):
                    return
                self._set(step=st)

                def prog(d, t, si=si):
                    frac = (d / t) if t else 1.0
                    self._set(done=min(total, base + int(n * (si + frac) / max(1, len(heavy)))))
                self._run_step(st, ids, prog)
            base += n
            self._set(done=min(total, base), folders_done=k + 1)
            now = time.monotonic()
            if heavy and (not did_rebuild or now - last_rebuild >= REBUILD_MIN_INTERVAL or k == len(folders) - 1):
                self._set(step="quality")
                self._rebuild(scope)
                did_rebuild = True
                last_rebuild = time.monotonic()
        if not folders or not did_rebuild:
            self._rebuild(scope)
        if cancelled(cancel):
            return
        # ③ 얼굴 (기존 xmp 이름 읽기는 모델 없이도, 검출은 모델 있을 때만)
        if "faces" in steps:
            self._faces(scope)

    def _check_free_space(self) -> None:
        """폴더마다 루트 볼륨 여유 공간 확인(F8). FREE_MIN_BYTES 미만이면 안내하고 멈춘다(이어 하기로 재개)."""
        try:
            free = shutil.disk_usage(self.root).free
        except OSError:
            return                                      # 하드가 빠진 경우는 다른 경로가 안내
        if free < config.FREE_MIN_BYTES:
            raise LowDiskSpace("하드 여유 공간이 부족해 분석을 멈췄어요")

    def _rel(self, item_id: int) -> str:
        r = self.db.conn().execute("SELECT rel FROM items WHERE id=?", (item_id,)).fetchone()
        return r["rel"] if r else ""

    def _run_step(self, st: str, ids: list[int], prog) -> None:
        from .meta import run_meta
        from .quality import run_quality
        from .thumbs import run_thumbs
        cancel = self.cancel_ev
        try:
            if st == "meta":
                res = run_meta(self.db, self.root, ids, prog, cancel)
                for w in res.get("warnings", []):
                    self._warn(w)
            elif st == "thumbs":
                run_thumbs(self.db, self.root, ids, prog, cancel, config.DECODE_WORKERS)
            elif st == "quality":
                run_quality(self.db, self.root, ids, prog, cancel, config.DECODE_WORKERS, True)
        except FileNotFoundError:
            if not os.path.isdir(self.root):            # 하드가 빠진 것 — 사진이 사라진 게 아니다(gone 표시 금지)
                raise
            self._mark_missing(ids)

    def _mark_missing(self, ids: list[int]) -> None:
        """단계 도중 파일이 사라짐(이동 등) — 없는 항목만 gone=1."""
        with self.db.transaction() as c:
            moving = {r[0] for r in c.execute("SELECT DISTINCT item_id FROM moves WHERE state='intent'")}
            for i in ids:
                if i in moving:
                    continue                            # 이동 도중(intent) 항목만 예외 — done 은 gone=1(scan 과 같은 규칙, F5)
                r = c.execute("SELECT rel FROM items WHERE id=?", (i,)).fetchone()
                if r and not os.path.exists(os.path.join(self.root, r["rel"])):
                    c.execute("UPDATE items SET gone=1 WHERE id=?", (i,))

    def _faces(self, scope: Scope) -> None:
        faces = load_faces()
        if faces is None:
            return
        try:
            if hasattr(faces, "read_xmp_people"):
                faces.read_xmp_people(self.db, self.root)
        except Exception as e:                           # noqa: BLE001
            self._warn(f"xmp 인물 읽기 실패: {e}")
        try:
            ready = faces.model_ready(self.app_root)
        except Exception:                                # noqa: BLE001
            ready = False
        if not ready or not hasattr(faces, "run_faces"):
            return
        ids = scope_item_ids(self.db, scope)
        self._set(step="faces", done=0, total=len(ids), folder=None)

        def prog(d, t):
            self._set(done=d, total=t)
        engine = faces.FaceEngine(self.app_root)
        faces.run_faces(self.db, self.root, engine, item_ids=ids, progress=prog, cancel=self.cancel_ev)
