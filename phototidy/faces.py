"""얼굴: 모델 받기 · 검출·임베딩 · xmp 견본 · 매칭 · 묶기 · 사람 조회/조작 · xmp 기록 (spec §6 · P4 · P6).

- 모델: InsightFace `buffalo_l`(SCRFD 검출 + ArcFace 512-d), onnxruntime CoreML EP.
  위치 = 워크트리 `.models.nosync/`(insightface root 형식: `models/buffalo_l/*.onnx`).
  **자동 다운로드 금지**: FaceAnalysis 는 모델 폴더가 없으면 스스로 받으므로 `model_ready()` 가 False 면 만들지 않는다.
  `download_model()` 은 사람 탭 "모델 받기" 버튼에서만 부른다.
- CoreML 컴파일 캐시: provider 옵션 `ModelCacheDirectory` = `.models.nosync/coreml-cache`
  (insightface 2.2 + onnxruntime 1.32 실측: 첫 로드 5.2s → 캐시 적중 0.35s, 2026-12-29).
- 검출 입력 = 1024 썸네일(EXIF 회전 반영). 박스는 썸네일 기준 정규화 [x0,y0,x1,y1] → 원본 회전 반영 좌표와 같다.
- 견본: xmp Regions(Type=Face, 이름 있음)를 검출 얼굴과 IoU≥0.3 탐욕 일대일 배정 → source=xmp, state=confirmed.
  Orientation≠1 사진은 견본을 만들지 않는다(osxphotos 의 회전 좌표 규칙 미확인 — spec §6).
- 상태: unknown(미배정; cluster 번호 또는 NULL=모르는 얼굴) · suggested(제안) · confirmed(확정) ·
  rejected(사용자가 묶음에서 뺌 — 다시 묶지 않음). 거절(face, person)은 face_rejects 에만.
- 보조 테이블(이 모듈이 CREATE IF NOT EXISTS): `xmp_people`(사이드카의 이름 — 모델 없이도 사람 목록),
  `face_meta`(배정 경로 via=suggest|cluster, 제안 점수, 기록된 xmp 묶음).
"""
from __future__ import annotations

import io
import json
import logging
import os
import secrets
import shutil
import tempfile
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger(__name__)

import numpy as np
from PIL import Image

from . import config, xmp
from .db import MOVED_IDS_SQL
from .scan import Scope

LICENSE_LINES = (
    "The pretrained models provided with this library are for non-commercial research only",
    "For open-sourced face recognition models (e.g., buffalo_l package), please contact "
    "recognition-oss-pack@insightface.ai for licensing.",
)
ACCURACY_NOTE = "제안 정확도: 아직 검증 안 됨"

AUX_SQL = """
CREATE TABLE IF NOT EXISTS xmp_people (
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  name TEXT NOT NULL,              -- NFC
  region INTEGER NOT NULL DEFAULT 0, -- 이 이름의 Face 영역이 있음
  PRIMARY KEY (item_id, name)
);
CREATE TABLE IF NOT EXISTS face_meta (
  face_id INTEGER PRIMARY KEY,
  via TEXT,                        -- 확정 경로: suggest | cluster (xmp 견본은 NULL)
  score REAL,                      -- 제안 점수(최대 코사인)
  written_batch TEXT               -- xmp 에 기록한 묶음
);
"""


# ====================================================================== 공용


def ensure_tables(db) -> None:
    db.conn().executescript(AUX_SQL)


def nfc(s: str | None) -> str:
    return unicodedata.normalize("NFC", (s or "").strip())


def _now() -> int:
    return int(time.time())


def _scope_ids(db, scope) -> set[int] | None:
    """scope(None | 폴더 목록 | Scope) 에 드는 gone=0 항목 id. None 이면 전체(gone=0)."""
    rows = db.conn().execute("SELECT id, rel FROM items WHERE gone=0").fetchall()
    if scope is None:
        return {r["id"] for r in rows}
    sc = scope if isinstance(scope, Scope) else Scope(list(scope))
    return {r["id"] for r in rows if sc.covers_file(r["rel"])}


def _moved_ids(c) -> set[int]:
    return {r[0] for r in c.execute(MOVED_IDS_SQL)}


def _emb(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def _box(text: str) -> list[float]:
    return [float(v) for v in json.loads(text)]


def _iou(a, b) -> float:
    iw = min(a[2], b[2]) - max(a[0], b[0])
    ih = min(a[3], b[3]) - max(a[1], b[1])
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def mwg_to_rect(x: float, y: float, w: float, h: float) -> list[float]:
    """MWG stArea(중심 x,y + 크기 w,h, 정규화) → [x0,y0,x1,y1]."""
    return [x - w / 2, y - h / 2, x + w / 2, y + h / 2]


def rect_to_mwg(box) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = box
    return ((x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0)


# ====================================================================== 모델


def model_dir(app_root) -> Path:
    """워크트리의 `.models.nosync/` (insightface root). 실제 가중치는 `<여기>/models/buffalo_l/`."""
    return Path(app_root) / config.MODELS_DIRNAME


def _pack_dir(models_root) -> Path:
    return Path(models_root) / "models" / config.FACE_MODEL_NAME


def model_ready(app_root=None, *, models_root=None) -> bool:
    root = Path(models_root) if models_root is not None else model_dir(app_root)
    d = _pack_dir(root)
    return all((d / f).is_file() and (d / f).stat().st_size > 0 for f in config.FACE_MODEL_FILES)


def _model_url() -> str:
    try:
        from insightface.utils.storage import model_zoo_download_url
        return model_zoo_download_url(f"{config.FACE_MODEL_NAME}.zip")
    except Exception:                                       # noqa: BLE001
        return ("https://github.com/deepinsight/insightface/releases/download/model-zoo/"
                f"{config.FACE_MODEL_NAME}.zip")


def _fetch(url: str, dst: Path, progress: Callable[[int, int], None] | None) -> None:
    """URL 을 dst 로 스트리밍 저장. progress(받은 바이트, 전체 바이트|0)."""
    import requests
    with requests.get(url, stream=True, timeout=60) as r:
        if r.status_code != 200:
            raise RuntimeError(f"모델 받기 실패: HTTP {r.status_code}")
        total = int(r.headers.get("content-length") or 0)
        got = 0
        with open(dst, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                if chunk:
                    f.write(chunk)
                    got += len(chunk)
                    if progress:
                        progress(got, total)


def download_model(app_root, progress: Callable[[int, int], None] | None = None) -> Path:
    """사람 탭 "모델 받기" 버튼 전용. insightface 기본 배포(model-zoo release 의 buffalo_l.zip)를
    `.models.nosync/models/buffalo_l/` 로 받는다(체크섬 검증은 TODOS). 이미 있으면 받지 않는다."""
    root = model_dir(app_root)
    dest = _pack_dir(root)
    if model_ready(models_root=root):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    zpath = dest.parent / f"{config.FACE_MODEL_NAME}.zip.part"
    _fetch(_model_url(), zpath, progress)
    tmp = Path(tempfile.mkdtemp(prefix=".extract-", dir=dest.parent))
    try:
        with zipfile.ZipFile(zpath) as zf:
            for m in zf.infolist():
                target = (tmp / m.filename).resolve()
                if not str(target).startswith(str(tmp.resolve()) + os.sep):
                    raise RuntimeError(f"zip 안 경로가 이상함: {m.filename}")
            zf.extractall(tmp)
        src = tmp
        if not any(tmp.glob("*.onnx")):                     # zip 이 폴더 하나로 감싼 경우
            subs = [p for p in tmp.iterdir() if p.is_dir() and any(p.glob("*.onnx"))]
            if len(subs) == 1:
                src = subs[0]
        if dest.exists():                                   # 덜 받은 이전 폴더(model_ready 가 False 였음)
            shutil.rmtree(dest)
        os.replace(src, dest)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        if zpath.exists():
            zpath.unlink()
    if not model_ready(models_root=root):
        raise RuntimeError("받은 모델에 필요한 파일이 없습니다: " + ", ".join(config.FACE_MODEL_FILES))
    return dest


class ModelNotReady(RuntimeError):
    pass


class FaceEngine:
    """InsightFace FaceAnalysis 래퍼. model_ready 가 False 면 ModelNotReady (FaceAnalysis 를 만들지 않음 —
    만들면 insightface 가 스스로 다운로드한다)."""

    def __init__(self, app_root=None, *, models_root=None, coreml: bool = True):
        root = Path(models_root) if models_root is not None else model_dir(app_root)
        if not model_ready(models_root=root):
            raise ModelNotReady("얼굴 모델이 없습니다, 사람 탭에서 '모델 받기'")
        from insightface.app import FaceAnalysis
        providers = ["CPUExecutionProvider"]
        kw: dict = {}
        self.cache_dir = None
        if coreml:
            import onnxruntime
            if "CoreMLExecutionProvider" in onnxruntime.get_available_providers():
                providers = ["CoreMLExecutionProvider", "CPUExecutionProvider"]
                self.cache_dir = root / config.FACE_COREML_CACHE
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                kw["provider_options"] = [{"ModelCacheDirectory": str(self.cache_dir)}, {}]
        t = time.perf_counter()
        self.app = FaceAnalysis(name=config.FACE_MODEL_NAME, root=str(root), providers=providers,
                                allowed_modules=["detection", "recognition"], **kw)
        self.app.prepare(ctx_id=0, det_size=(config.FACE_DET_SIZE, config.FACE_DET_SIZE))
        self.load_s = time.perf_counter() - t
        self.providers = providers

    def detect(self, rgb: Image.Image) -> list[tuple[list[float], float, np.ndarray]]:
        """RGB 이미지 → [(픽셀 박스 [x0,y0,x1,y1], det, 정규화 512-d float32)]."""
        bgr = np.asarray(rgb.convert("RGB"))[:, :, ::-1].copy()
        out = []
        for f in self.app.get(bgr):
            out.append(([float(v) for v in f.bbox], float(f.det_score),
                        np.asarray(f.normed_embedding, dtype=np.float32)))
        return out


# ====================================================================== 검출


def _default_image(root, item_id: int, rel: str) -> Image.Image:
    """1024 썸네일(회전 반영). 썸네일이 아직 없으면 원본에서 같은 방식으로 디코딩."""
    from . import thumbs
    p = thumbs.thumb_path(root, item_id)
    if p.is_file():
        with Image.open(p) as im:
            im.load()
            return im.convert("RGB")
    return thumbs.decode_thumb(os.path.join(str(root), rel))


def _mark_step(c, item_id: int) -> None:
    c.execute("INSERT INTO steps(item_id, step, ver) VALUES(?,?,?) "
              "ON CONFLICT(item_id, step) DO UPDATE SET ver=excluded.ver",
              (item_id, config.STEP_FACES, config.STEP_VERSIONS[config.STEP_FACES]))


def _cancelled(cancel) -> bool:
    if cancel is None:
        return False
    return bool(cancel.is_set()) if hasattr(cancel, "is_set") else bool(cancel())


def pending_face_items(db, item_ids: Iterable[int] | None = None) -> list[int]:
    ver = config.STEP_VERSIONS[config.STEP_FACES]
    rows = db.conn().execute(
        "SELECT i.id FROM items i LEFT JOIN steps s ON s.item_id=i.id AND s.step=? "
        "WHERE i.gone=0 AND i.kind='photo' AND (s.ver IS NULL OR s.ver<?) ORDER BY i.id",
        (config.STEP_FACES, ver)).fetchall()
    ids = [r[0] for r in rows]
    if item_ids is not None:
        want = set(item_ids)
        ids = [i for i in ids if i in want]
    return ids


def detect_faces(db, root, item_ids: Iterable[int] | None, engine,
                 progress: Callable[[int, int], None] | None = None, cancel=None,
                 image_for: Callable[[int, str], Image.Image] | None = None) -> dict:
    """faces 단계가 안 끝난 사진(kind=photo, gone=0)에서 얼굴 검출·임베딩 → faces 저장, steps 에 'faces'.

    image_for(item_id, rel) → 회전 반영 RGB 이미지(기본: 1024 썸네일). 박스는 그 이미지 기준 정규화.
    다시 검출하는 항목은 확정(confirmed) 얼굴만 남기고 나머지를 지운다. 원본이 사라졌으면 gone=1.
    반환 {done, faces, gone, errors[], ms_per_image}."""
    ensure_tables(db)
    ids = pending_face_items(db, item_ids)
    total = len(ids)
    summary = {"done": 0, "faces": 0, "gone": 0, "errors": [], "ms_per_image": None}
    getimg = image_for or (lambda iid, rel: _default_image(root, iid, rel))
    spent = 0.0
    with db.batch() as b:
        c = db.conn()
        for n, iid in enumerate(ids, 1):
            if _cancelled(cancel):
                break
            r = c.execute("SELECT rel FROM items WHERE id=?", (iid,)).fetchone()
            try:
                im = getimg(iid, r["rel"])
            except FileNotFoundError:
                if c.execute("SELECT 1 FROM moves WHERE item_id=? AND state='intent' LIMIT 1", (iid,)).fetchone():
                    continue                                # 이동 도중(intent) — gone 아님(scan 과 같은 규칙, F5)
                c.execute("UPDATE items SET gone=1 WHERE id=?", (iid,))
                summary["gone"] += 1
                b.tick()
                continue
            except Exception as e:                          # noqa: BLE001
                summary["errors"].append((iid, f"{type(e).__name__}: {e}"))
                continue
            W, H = im.size
            t = time.perf_counter()
            found = engine.detect(im)
            spent += time.perf_counter() - t
            keep_boxes = [_box(x["box"]) for x in c.execute(
                "SELECT box FROM faces WHERE item_id=? AND state='confirmed'", (iid,))]
            # 지워질 얼굴의 사용자 판단(묶음에서 뺌=rejected · "이 사람 아님"=face_rejects)은 같은 자리
            # (박스 IoU ≥ 0.5) 새 얼굴로 이월한다(F4) — 재검출해도 뺀 얼굴이 다시 묶이거나 제안되지 않게.
            old_faces = []
            for x in c.execute("SELECT id, box, state, person_id, (state='suggested' AND source=?) AS carried "
                               "FROM faces WHERE item_id=? AND state!='confirmed'",
                               (config.FACE_SOURCE_CARRIED, iid)).fetchall():
                rj = [y[0] for y in c.execute("SELECT person_id FROM face_rejects WHERE face_id=?", (x["id"],))]
                if x["state"] == "rejected" or rj or x["carried"]:
                    old_faces.append({"box": _box(x["box"]), "rejected": x["state"] == "rejected", "rejects": rj,
                                      "person": x["person_id"] if x["carried"] else None, "used": False})
            c.execute("DELETE FROM face_meta WHERE face_id IN "
                      "(SELECT id FROM faces WHERE item_id=? AND state!='confirmed')", (iid,))
            c.execute("DELETE FROM face_rejects WHERE face_id IN "
                      "(SELECT id FROM faces WHERE item_id=? AND state!='confirmed')", (iid,))
            c.execute("DELETE FROM faces WHERE item_id=? AND state!='confirmed'", (iid,))
            for (x0, y0, x1, y1), det, emb in found:
                if det < config.FACE_DET_MIN or min(x1 - x0, y1 - y0) < config.FACE_MIN_PX:
                    continue
                box = [max(0.0, x0 / W), max(0.0, y0 / H), min(1.0, x1 / W), min(1.0, y1 / H)]
                if any(_iou(box, k) >= 0.5 for k in keep_boxes):
                    continue                                 # 이미 확정된 얼굴과 같은 자리
                prev = None
                best_iou = 0.5
                for o in old_faces:
                    if not o["used"]:
                        v = _iou(box, o["box"])
                        if v >= best_iou:
                            prev, best_iou = o, v
                if prev is not None:
                    prev["used"] = True
                state = "rejected" if prev is not None and prev["rejected"] else "unknown"
                person, source = None, "auto"
                if prev is not None and prev["person"] is not None:      # 이어 붙임에서 내린 인물 제안(F14) 이월
                    state, person, source = "suggested", prev["person"], config.FACE_SOURCE_CARRIED
                fid = c.execute("INSERT INTO faces(item_id, box, det, emb, person_id, source, state, cluster) "
                                "VALUES(?,?,?,?,?,?,?,NULL)",
                                (iid, json.dumps([round(v, 6) for v in box]), det,
                                 np.asarray(emb, dtype=np.float32).tobytes(), person, source, state)).lastrowid
                if prev is not None:
                    c.executemany("INSERT OR IGNORE INTO face_rejects(face_id, person_id) VALUES(?,?)",
                                  [(fid, pid) for pid in prev["rejects"]])
                summary["faces"] += 1
            for o in old_faces:                              # F15: 이월 못 한 이어 붙임 제안은 조용히 사라지지 않게 알림
                if o["person"] is not None and not o["used"]:
                    log.warning("재검출에서 같은 자리(IoU≥0.5) 얼굴을 못 찾아 이어 붙임 인물 제안이 사라짐: "
                                "item=%s person=%s rel=%s", iid, o["person"], r["rel"])
            _mark_step(c, iid)
            summary["done"] += 1
            b.tick()
            if progress:
                progress(n, total)
    if summary["done"]:
        summary["ms_per_image"] = round(spent * 1000 / summary["done"], 1)
    return summary


# ====================================================================== xmp 이름 · 견본


def _person_id(c, name: str) -> int:
    name = nfc(name)
    r = c.execute("SELECT id FROM persons WHERE name=?", (name,)).fetchone()
    if r:
        return r[0]
    return c.execute("INSERT INTO persons(name) VALUES(?)", (name,)).lastrowid


def _xmp_infos(root, c, item_id: int) -> list:
    out = []
    for r in c.execute("SELECT rel FROM companions WHERE item_id=? AND role='xmp' ORDER BY rel", (item_id,)):
        info = xmp.read_xmp(os.path.join(str(root), r["rel"]))
        if info is not None and info.ok:
            out.append(info)
    return out


def read_xmp_people(db, root, item_ids: Iterable[int] | None = None) -> dict:
    """사이드카의 인물 이름(PersonInImage ∪ Face 영역 이름)을 xmp_people 에 다시 채우고 persons 를 만든다.
    모델 없이도 사람 탭 목록이 보이게 하는 단계. 반환 {items, names}."""
    ensure_tables(db)
    c = db.conn()
    if item_ids is None:
        ids = [r[0] for r in c.execute("SELECT id FROM items WHERE gone=0 AND has_xmp=1")]
    else:
        ids = list(item_ids)
    n_names = 0
    with db.transaction():
        for iid in ids:
            c.execute("DELETE FROM xmp_people WHERE item_id=?", (iid,))
            names: dict[str, int] = {}
            for info in _xmp_infos(root, c, iid):
                for p in info.persons:
                    if nfc(p):
                        names.setdefault(nfc(p), 0)
                for rg in info.regions:
                    if nfc(rg.name) and (rg.type or "Face").lower() == "face":
                        names[nfc(rg.name)] = 1
            for name, region in names.items():
                _person_id(c, name)
                c.execute("INSERT INTO xmp_people(item_id, name, region) VALUES(?,?,?)", (iid, name, region))
                n_names += 1
    return {"items": len(ids), "names": n_names}


def _rotated(orientation) -> bool:
    return orientation not in (None, 1)


def build_exemplars(db, root, item_ids: Iterable[int] | None = None) -> dict:
    """xmp Face 영역 ↔ 검출 얼굴을 IoU≥0.3 탐욕 일대일 배정 → source=xmp, state=confirmed.
    Orientation≠1 사진은 견본을 만들지 않는다. 반환 {created, rotated_excluded, unmatched}."""
    ensure_tables(db)
    c = db.conn()
    q = ("SELECT id, orientation FROM items WHERE gone=0 AND has_xmp=1 AND kind='photo' "
         "AND id IN (SELECT item_id FROM faces)")
    rows = c.execute(q).fetchall()
    if item_ids is not None:
        want = set(item_ids)
        rows = [r for r in rows if r["id"] in want]
    out = {"created": 0, "rotated_excluded": 0, "unmatched": 0}
    with db.transaction():
        for r in rows:
            regions = []
            for info in _xmp_infos(root, c, r["id"]):
                for rg in info.regions:
                    if nfc(rg.name) and (rg.type or "Face").lower() == "face":
                        regions.append((nfc(rg.name), mwg_to_rect(rg.x, rg.y, rg.w, rg.h)))
            if not regions:
                continue
            if _rotated(r["orientation"]):
                out["rotated_excluded"] += 1
                continue
            faces = c.execute("SELECT id, box, person_id, state, source FROM faces WHERE item_id=?",
                              (r["id"],)).fetchall()
            pairs = []
            for fi, f in enumerate(faces):
                fb = _box(f["box"])
                for ri, (_, rb) in enumerate(regions):
                    v = _iou(fb, rb)
                    if v >= config.FACE_IOU_MIN:
                        pairs.append((v, fi, ri))
            used_f, used_r = set(), set()
            for v, fi, ri in sorted(pairs, reverse=True):
                if fi in used_f or ri in used_r:
                    continue
                used_f.add(fi)
                used_r.add(ri)
                f = faces[fi]
                pid = _person_id(c, regions[ri][0])
                if f["state"] == "confirmed" and (f["person_id"] == pid or f["source"] != "xmp"):
                    continue                                 # 이미 같은 사람 · 사용자가 다른 사람으로 확정 — 그대로
                c.execute("UPDATE faces SET person_id=?, source='xmp', state='confirmed', cluster=NULL WHERE id=?",
                          (pid, f["id"]))
                c.execute("INSERT INTO face_meta(face_id, via, score, written_batch) VALUES(?,NULL,NULL,NULL) "
                          "ON CONFLICT(face_id) DO UPDATE SET via=NULL, score=NULL", (f["id"],))
                out["created"] += 1
            out["unmatched"] += len(regions) - len(used_r)
    return out


# ====================================================================== 매칭 · 묶기


def _exemplar_matrix(c) -> tuple[list[int], dict[int, np.ndarray]]:
    by: dict[int, list[np.ndarray]] = {}
    for r in c.execute("SELECT person_id, emb FROM faces WHERE state='confirmed' AND person_id IS NOT NULL "
                       "AND emb IS NOT NULL"):
        by.setdefault(r["person_id"], []).append(_emb(r["emb"]))
    pids = sorted(by)
    return pids, {p: np.stack(by[p]) for p in pids}


def match_faces(db) -> dict:
    """미배정(unknown)·기존 제안 얼굴을 확정 견본과 비교해 제안을 다시 만든다.
    인물별 점수 = 그 인물 확정 얼굴과의 최대 코사인. 인물≥2: 1위≥0.45 이고 1·2위 차≥0.08. 인물 1명: ≥0.50.
    1위 인물이 face_rejects 에 있으면 제안하지 않는다. 반환 {suggested, persons}."""
    ensure_tables(db)
    c = db.conn()
    out = {"suggested": 0, "persons": 0}
    with db.transaction():
        c.execute("UPDATE faces SET state='unknown', person_id=NULL WHERE state='suggested' AND source!=?",
                  (config.FACE_SOURCE_CARRIED,))         # 이어 붙임에서 내린 제안(F14)은 유지
        c.execute("UPDATE faces SET source='auto' WHERE source=? AND state!='suggested'",
                  (config.FACE_SOURCE_CARRIED,))         # F15: 제안이 아닌데 남은 carried 표시는 지움
        c.execute("UPDATE face_meta SET score=NULL WHERE face_id IN (SELECT id FROM faces WHERE state='unknown')")
        pids, ex = _exemplar_matrix(c)
        out["persons"] = len(pids)
        if not pids:
            return out
        rejects: dict[int, set[int]] = {}
        for r in c.execute("SELECT face_id, person_id FROM face_rejects"):
            rejects.setdefault(r[0], set()).add(r[1])
        for r in c.execute("SELECT id, emb FROM faces WHERE state='unknown' AND emb IS NOT NULL").fetchall():
            e = _emb(r["emb"])
            scores = sorted(((float(np.max(ex[p] @ e)), p) for p in pids), reverse=True)
            best, bp = scores[0]
            if len(scores) >= 2:
                ok = best >= config.FACE_MATCH_MIN and best - scores[1][0] >= config.FACE_MATCH_MARGIN
            else:
                ok = best >= config.FACE_MATCH_SINGLE_MIN
            if not ok or bp in rejects.get(r["id"], ()):
                continue
            c.execute("UPDATE faces SET state='suggested', person_id=?, cluster=NULL, "
                      "source=CASE WHEN source=? THEN 'auto' ELSE source END WHERE id=?",
                      (bp, config.FACE_SOURCE_CARRIED, r["id"]))   # 새 제안은 carried 아님(F15)
            c.execute("INSERT INTO face_meta(face_id, score) VALUES(?,?) "
                      "ON CONFLICT(face_id) DO UPDATE SET score=excluded.score", (r["id"], round(best, 4)))
            out["suggested"] += 1
    return out


def cluster_faces(db) -> dict:
    """남은 얼굴(state=unknown) DBSCAN(cosine, eps 0.5, min_samples 3). 노이즈 = cluster NULL(모르는 얼굴).
    확정·제안·rejected(묶음에서 뺀 얼굴)는 건드리지 않는다. 반환 {clusters, clustered, noise}."""
    ensure_tables(db)
    c = db.conn()
    rows = c.execute("SELECT id, emb FROM faces WHERE state='unknown' AND emb IS NOT NULL ORDER BY id").fetchall()
    out = {"clusters": 0, "clustered": 0, "noise": len(rows)}
    with db.transaction():
        c.execute("UPDATE faces SET cluster=NULL WHERE state IN ('unknown','rejected')")
        if len(rows) < config.DBSCAN_MIN_SAMPLES:
            return out
        from sklearn.cluster import DBSCAN
        E = np.stack([_emb(r["emb"]) for r in rows])
        labels = DBSCAN(eps=config.DBSCAN_EPS, min_samples=config.DBSCAN_MIN_SAMPLES,
                        metric="cosine").fit_predict(E)
        # 번호: 큰 묶음부터 1, 2, ...
        sizes: dict[int, int] = {}
        for lb in labels:
            if lb >= 0:
                sizes[int(lb)] = sizes.get(int(lb), 0) + 1
        order = {lb: i + 1 for i, lb in enumerate(sorted(sizes, key=lambda k: (-sizes[k], k)))}
        for r, lb in zip(rows, labels):
            if lb >= 0:
                c.execute("UPDATE faces SET cluster=? WHERE id=?", (order[int(lb)], r["id"]))
        out["clusters"] = len(order)
        out["clustered"] = int(sum(sizes.values()))
        out["noise"] = len(rows) - out["clustered"]
    return out


def run_faces(db, root, engine, item_ids=None, progress=None, cancel=None, image_for=None) -> dict:
    """얼굴 단계 전체(증분): 검출 → xmp 이름 → 견본 → 매칭 → 묶기."""
    det = detect_faces(db, root, item_ids, engine, progress, cancel, image_for)
    if _cancelled(cancel):
        return {"detect": det, "cancelled": True}
    return {"detect": det, "xmp": read_xmp_people(db, root), "exemplars": build_exemplars(db, root),
            "match": match_faces(db), "cluster": cluster_faces(db)}


# ====================================================================== 조회 · 조작 (API 가 부름)


def rotated_excluded_count(db, scope=None) -> int:
    ensure_tables(db)
    ids = _scope_ids(db, scope)
    rows = db.conn().execute(
        "SELECT DISTINCT i.id, i.orientation FROM items i JOIN xmp_people x ON x.item_id=i.id "
        "WHERE x.region=1 AND i.kind='photo'").fetchall()
    return sum(1 for r in rows if r["id"] in ids and _rotated(r["orientation"]))


def people_summary(db, scope=None) -> dict:
    """사람 탭 데이터. persons=[{id,name,count,suggested,source}] (count = xmp 이름 또는 확정 얼굴이 있는 사진 수),
    clusters=[{id,size,faces:[{face_id,item_id,dist}]}] (중심에서 먼 순), suggestions=[{face_id,item_id,person_id,name,score}],
    unknown_count(묶음 없는 미배정 + 뺀 얼굴), rotated_excluded, accuracy_note."""
    ensure_tables(db)
    c = db.conn()
    ids = _scope_ids(db, scope)
    persons = {r["id"]: {"id": r["id"], "name": r["name"], "count": 0, "suggested": 0, "source": "manual"}
               for r in c.execute("SELECT id, name FROM persons ORDER BY name")}
    by_name = {p["name"]: p for p in persons.values()}
    photos: dict[int, set[int]] = {}
    for r in c.execute("SELECT item_id, name FROM xmp_people"):
        p = by_name.get(r["name"])
        if p is None or r["item_id"] not in ids:
            continue
        p["source"] = "xmp"
        photos.setdefault(p["id"], set()).add(r["item_id"])
    suggestions = []
    clusters: dict[int, list] = {}
    unknown = 0
    for r in c.execute("SELECT f.id, f.item_id, f.person_id, f.state, f.cluster, f.emb, f.source, m.score "
                       "FROM faces f LEFT JOIN face_meta m ON m.face_id=f.id ORDER BY f.id"):
        if r["item_id"] not in ids:
            continue
        st = r["state"]
        if st == "confirmed" and r["person_id"] in persons:
            photos.setdefault(r["person_id"], set()).add(r["item_id"])
            if r["source"] == "xmp":
                persons[r["person_id"]]["source"] = "xmp"
        elif st == "suggested" and r["person_id"] in persons:
            persons[r["person_id"]]["suggested"] += 1
            if len(suggestions) < config.FACE_SUGGEST_PAGE_MAX:
                suggestions.append({"face_id": r["id"], "item_id": r["item_id"], "person_id": r["person_id"],
                                    "name": persons[r["person_id"]]["name"], "score": r["score"]})
        elif st == "unknown" and r["cluster"] is not None:
            clusters.setdefault(r["cluster"], []).append((r["id"], r["item_id"], _emb(r["emb"])))
        elif st in ("unknown", "rejected"):
            unknown += 1
    for pid, s in photos.items():
        persons[pid]["count"] = len(s)
    out_clusters = []
    for cid in sorted(clusters):
        mem = clusters[cid]
        E = np.stack([m[2] for m in mem])
        cen = E.mean(axis=0)
        n = float(np.linalg.norm(cen)) or 1.0
        dist = 1.0 - (E @ (cen / n))
        faces = sorted(({"face_id": m[0], "item_id": m[1], "dist": round(float(d), 4)} for m, d in zip(mem, dist)),
                       key=lambda x: -x["dist"])
        out_clusters.append({"id": cid, "size": len(mem), "faces": faces})
    plist = [p for p in persons.values() if p["count"] or p["suggested"]]
    plist.sort(key=lambda p: (-p["count"], p["name"]))
    return {"persons": plist, "clusters": out_clusters, "suggestions": suggestions, "unknown_count": unknown,
            "rotated_excluded": rotated_excluded_count(db, scope), "accuracy_note": ACCURACY_NOTE}


def _check_ids(face_ids) -> list[int]:
    ids = [int(x) for x in face_ids]
    if len(ids) > config.XMP_WRITE_MAX_FACES:
        raise ValueError(f"한 번에 얼굴 {config.XMP_WRITE_MAX_FACES}개까지 (요청 {len(ids)}개)")
    return ids


def create_person(db, name: str) -> dict:
    """이름(NFC·앞뒤 공백 제거)이 정확히 같은 인물이 있으면 그걸 반환, 없으면 새로. {id, name, created}."""
    n = nfc(name)
    if not n:
        raise ValueError("이름이 비었습니다")
    with db.transaction() as c:
        r = c.execute("SELECT id FROM persons WHERE name=?", (n,)).fetchone()
        if r:
            return {"id": r[0], "name": n, "created": False}
        pid = c.execute("INSERT INTO persons(name) VALUES(?)", (n,)).lastrowid
    return {"id": pid, "name": n, "created": True}


def assign(db, face_ids, person_id: int) -> dict:
    """얼굴들을 인물로 확정(source=manual, state=confirmed). 요청당 최대 60개(초과면 ValueError).
    via = 그 인물로 제안돼 있던 얼굴이면 'suggest', 아니면 'cluster'. 반환 {assigned}."""
    ensure_tables(db)
    ids = _check_ids(face_ids)
    with db.transaction() as c:
        if not c.execute("SELECT 1 FROM persons WHERE id=?", (person_id,)).fetchone():
            raise ValueError("없는 인물")
        n = 0
        for fid in ids:
            f = c.execute("SELECT state, person_id FROM faces WHERE id=?", (fid,)).fetchone()
            if f is None:
                continue
            via = "suggest" if f["state"] == "suggested" and f["person_id"] == person_id else "cluster"
            c.execute("UPDATE faces SET person_id=?, source='manual', state='confirmed', cluster=NULL WHERE id=?",
                      (person_id, fid))
            c.execute("DELETE FROM face_rejects WHERE face_id=? AND person_id=?", (fid, person_id))
            c.execute("INSERT INTO face_meta(face_id, via) VALUES(?,?) "
                      "ON CONFLICT(face_id) DO UPDATE SET via=excluded.via, written_batch=NULL", (fid, via))
            n += 1
    return {"assigned": n}


def reject(db, face_ids, person_id: int) -> dict:
    """이 얼굴은 이 인물이 아님(DB 에만). 그 인물로 제안·확정(직접)돼 있었으면 미배정으로. 이후 같은 쌍은 제안 안 함."""
    ensure_tables(db)
    ids = _check_ids(face_ids)
    with db.transaction() as c:
        for fid in ids:
            c.execute("INSERT OR IGNORE INTO face_rejects(face_id, person_id) VALUES(?,?)", (fid, person_id))
            c.execute("UPDATE faces SET state='unknown', person_id=NULL, "
                      "source=CASE WHEN source=? THEN 'auto' ELSE source END WHERE id=? AND person_id=? "
                      "AND (state='suggested' OR (state='confirmed' AND source='manual'))",
                      (config.FACE_SOURCE_CARRIED, fid, person_id))   # 거절하면 carried 표시도 지움(F15)
    return {"rejected": len(ids)}


def remove_from_cluster(db, face_ids) -> dict:
    """묶음에서 빼기 → state=rejected(다시 묶지 않음, 모르는 얼굴로 셈)."""
    ids = _check_ids(face_ids)
    with db.transaction() as c:
        n = 0
        for fid in ids:
            n += c.execute("UPDATE faces SET state='rejected', cluster=NULL WHERE id=? AND state='unknown'",
                           (fid,)).rowcount
    return {"removed": n}


def face_crop(db, root, face_id: int, image_for=None) -> bytes:
    """얼굴 크롭 JPEG(긴 변 160, 여백 25%). 없으면 KeyError."""
    r = db.conn().execute("SELECT f.box, i.id AS item_id, i.rel FROM faces f JOIN items i ON i.id=f.item_id "
                          "WHERE f.id=?", (int(face_id),)).fetchone()
    if r is None:
        raise KeyError(face_id)
    im = (image_for or (lambda iid, rel: _default_image(root, iid, rel)))(r["item_id"], r["rel"])
    W, H = im.size
    x0, y0, x1, y1 = _box(r["box"])
    pw, ph = (x1 - x0) * config.FACE_CROP_PAD, (y1 - y0) * config.FACE_CROP_PAD
    box = (int(max(0, (x0 - pw) * W)), int(max(0, (y0 - ph) * H)),
           int(min(W, (x1 + pw) * W)), int(min(H, (y1 + ph) * H)))
    crop = im.crop(box)
    crop.thumbnail((config.FACE_CROP_EDGE, config.FACE_CROP_EDGE))
    buf = io.BytesIO()
    crop.convert("RGB").save(buf, format="JPEG", quality=config.THUMB_JPEG_QUALITY)
    return buf.getvalue()


# ====================================================================== xmp 기록


XMP_IN_TRASH_REASON = f"원래 xmp 가 아직 {config.TRASH_DIRNAME} 에 있어요. 기록 탭에서 먼저 되돌리기"


def _xmp_in_trash_ids(c) -> set[int]:
    """F16: xmp 동반의 moves done 행이 남은 항목(원래 사이드카가 아직 휴지 쪽) — 새 사이드카를 만들면 되돌릴 때 갈라진다."""
    return {r[0] for r in c.execute("SELECT DISTINCT item_id FROM moves WHERE state='done' AND lower(src) LIKE ?",
                                    ("%" + config.XMP_EXT,))}


def _write_targets(db, scope, skipped: list | None = None) -> dict[int, list]:
    """xmp 에 아직 안 쓴 사용자 확정 얼굴(source=manual) — moves intent/done·gone 항목 제외. {item_id: [rows]}.
    원래 xmp 가 아직 휴지 쪽에 있는 항목도 건너뛰고 skipped 에 [{item_id, rel, reason}] 로 남긴다(F16)."""
    ensure_tables(db)
    c = db.conn()
    ids = _scope_ids(db, scope)
    moved = _moved_ids(c)
    xmp_trash = _xmp_in_trash_ids(c)
    out: dict[int, list] = {}
    seen_skip: set[int] = set()
    for r in c.execute("SELECT f.id, f.item_id, f.box, f.person_id, p.name, m.via FROM faces f "
                       "JOIN persons p ON p.id=f.person_id LEFT JOIN face_meta m ON m.face_id=f.id "
                       "WHERE f.state='confirmed' AND f.source='manual' AND m.written_batch IS NULL ORDER BY f.id"):
        if r["item_id"] in ids and r["item_id"] not in moved:
            if r["item_id"] in xmp_trash:
                if skipped is not None and r["item_id"] not in seen_skip:
                    seen_skip.add(r["item_id"])
                    it = c.execute("SELECT rel FROM items WHERE id=?", (r["item_id"],)).fetchone()
                    skipped.append({"item_id": r["item_id"], "rel": it["rel"] if it else None,
                                    "reason": XMP_IN_TRASH_REASON})
                continue
            out.setdefault(r["item_id"], []).append(r)
    return out


def xmp_preview(db, scope=None) -> dict:
    """xmp 기록 전 요약: persons=[{person_id,name,photos}], suggest_confirmed(제안 확인 N), cluster_named(묶음 이름 N),
    photos(대상 사진 수). moves done·gone 항목은 빠진다."""
    skipped: list[dict] = []
    tg = _write_targets(db, scope, skipped)
    per: dict[int, dict] = {}
    sug = clu = 0
    for iid, rows in tg.items():
        for r in rows:
            p = per.setdefault(r["person_id"], {"person_id": r["person_id"], "name": r["name"], "photos": set()})
            p["photos"].add(iid)
            if r["via"] == "suggest":
                sug += 1
            else:
                clu += 1
    persons = sorted(({"person_id": p["person_id"], "name": p["name"], "photos": len(p["photos"])}
                      for p in per.values()), key=lambda x: (-x["photos"], x["name"]))
    return {"persons": persons, "suggest_confirmed": sug, "cluster_named": clu, "photos": len(tg),
            "skipped": skipped}


def _new_batch() -> str:
    return "x" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def backup_dir(root, batch: str) -> Path:
    return Path(root) / config.ORGANIZER_DIRNAME / "xmp-backup" / batch


def xmp_write_batch(db, root, scope=None) -> dict:
    """확정 이름을 사이드카에 기록(P4: xmp.plan_write/apply_write — 백업·추가만·보존 검증).
    Orientation≠1 은 PersonInImage 만(xmp.plan_write 가 처리). 반환 {batch, written, created, conflicts[], errors[]}."""
    skipped: list[dict] = []
    tg = _write_targets(db, scope, skipped)
    batch = _new_batch()
    bdir = backup_dir(root, batch)
    c = db.conn()
    res = {"batch": batch, "written": 0, "created": 0, "conflicts": [], "errors": [], "skipped": skipped}
    with db.transaction():
        c.execute("INSERT INTO xmp_batches(batch, at, state) VALUES(?,?,'writing')", (batch, _now()))
    for iid, rows in tg.items():
        it = c.execute("SELECT rel, orientation, w, h FROM items WHERE id=?", (iid,)).fetchone()
        photo = Path(root) / it["rel"]
        if not photo.is_file():                          # F12: 사진이 없으면 쓰지 않음(고아 xmp 방지)
            res["errors"].append({"item_id": iid, "rel": it["rel"], "missing_photo": True,
                                  "error": "사진 파일이 없음(옮겨졌거나 지워짐) — 건너뜀"})
            continue
        names, regions = [], []
        for r in rows:
            if r["name"] not in names:
                names.append(r["name"])
            x, y, w, h = rect_to_mwg(_box(r["box"]))
            regions.append(xmp.Region(name=r["name"], x=x, y=y, w=w, h=h, type="Face"))
        orient = it["orientation"] if it["orientation"] is not None else 1
        dims = (it["w"], it["h"]) if it["w"] and it["h"] else None
        plan = xmp.plan_write(photo, names, regions, orient, dims=dims)
        if plan.error:
            res["errors"].append({"item_id": iid, "rel": it["rel"], "error": plan.error})
            continue
        pre_sha = xmp._stamp(plan.target)[0] if plan.target_exists else None
        wr = xmp.apply_write(plan, bdir, root=root)      # 백업 = xmp-backup/<batch>/<rel> (P4)
        for cf in wr.conflicts:
            res["conflicts"].append(dict(cf, item_id=iid, rel=it["rel"]))
        if not wr.ok:
            res["errors"].append({"item_id": iid, "rel": it["rel"], "error": wr.error})
            continue
        conflicted = {nfc(cf["name"]) for cf in wr.conflicts}
        with db.transaction():
            if wr.added_values:
                c.execute("INSERT INTO xmp_writes(batch, item_id, path, added, created) VALUES(?,?,?,?,?)",
                          (batch, iid, str(wr.path), json.dumps(wr.to_dict(), ensure_ascii=False),
                           1 if wr.created else 0))
                res["written"] += 1
                res["created"] += 1 if wr.created else 0
                _rechain(c, str(wr.path), pre_sha, wr.sha256)
            for r in rows:
                if r["name"] not in conflicted:
                    c.execute("UPDATE face_meta SET written_batch=? WHERE face_id=?", (batch, r["id"]))
        db.fullfsync()
    with db.transaction():
        c.execute("UPDATE xmp_batches SET state='done' WHERE batch=?", (batch,))
    return res


def _rechain(c, path: str, old_sha: str | None, new_sha: str | None, skip_id: int | None = None) -> None:
    """F12: 우리 앱이 같은 사이드카를 다시 쓰거나 되돌렸을 때, 그 직전 내용(old_sha)을 기대하던 다른 묶음 기록의
    기대값을 새 내용으로 옮긴다. 그 사이 다른 앱이 고쳤으면 old_sha 와 안 맞아 그대로 → 되돌리기에서 '바뀜' 으로 잡힌다."""
    if not old_sha or not new_sha or old_sha == new_sha:
        return
    for r in c.execute("SELECT id, added FROM xmp_writes WHERE path=?", (path,)).fetchall():
        if r["id"] == skip_id:
            continue
        try:
            rec = json.loads(r["added"])
        except ValueError:
            continue
        if not rec.get("undone") and rec.get("sha256") == old_sha:
            rec["sha256"] = new_sha
            c.execute("UPDATE xmp_writes SET added=? WHERE id=?", (json.dumps(rec, ensure_ascii=False), r["id"]))


def xmp_undo_batch(db, root, batch: str) -> dict:
    """이 묶음이 추가한 값만 제거(xmp.undo_write). 새로 만든 사이드카는 `_organizer/xmp-backup/<batch>/undone/` 으로 이동.
    반환 {batch, undone, failed[]}."""
    ensure_tables(db)
    c = db.conn()
    row = c.execute("SELECT state FROM xmp_batches WHERE batch=?", (batch,)).fetchone()
    if not row:
        raise KeyError(batch)
    trash = backup_dir(root, batch) / "undone"
    out = {"batch": batch, "undone": 0, "failed": []}
    if row["state"] == "undone":                         # 이미 되돌린 묶음 — 아무것도 안 함(F4)
        return dict(out, noop=True)
    out["already"] = 0
    for r in c.execute("SELECT id, item_id, path, added FROM xmp_writes WHERE batch=? ORDER BY id DESC",
                       (batch,)).fetchall():
        rec = json.loads(r["added"])
        if rec.get("undone"):                            # F11: 앞선 시도에서 이미 되돌림 — 건너뜀(재시도 멱등)
            out["already"] += 1
            continue
        u = xmp.undo_write(rec, trash, root=root, check_unchanged=True)
        if u.ok and u.action == "missing" and rec.get("created") and rec.get("path"):
            # F11·F12: 앞선 시도가 옮기고 표시 전에 멈춤 — 그 기록의 **정확한** 휴지 자리(루트 기준 상대경로)에
            # 있고 내용도 쓴 그대로일 때만 성공으로 본다(다른 폴더의 같은 이름 파일과 섞지 않음).
            exact = Path(rec["trashed_to"]) if rec.get("trashed_to") else xmp.trash_dest(rec["path"], trash, root)
            if exact.is_file() and (not rec.get("sha256") or xmp._stamp(exact)[0] == rec["sha256"]):
                u = xmp.UndoResult(ok=True, path=u.path, action="moved_to_trash", trashed_to=exact)
        if u.action == "changed":
            out["failed"].append({"item_id": r["item_id"], "path": r["path"], "changed": True, "error": u.error})
        elif u.ok and u.action == "missing":               # F10: 사이드카가 없음 — 사진이 옮겨졌을 수 있다, 되돌린 게 아님
            out["failed"].append({"item_id": r["item_id"], "path": r["path"], "missing": True,
                                  "error": "사이드카를 찾지 못함(사진이 옮겨졌을 수 있음)"})
        elif u.ok:
            out["undone"] += 1
            rec["undone"] = True                         # F11: 행마다 완료 표시 — 다음 시도에서 실패로 잡히지 않게
            if u.trashed_to is not None:
                rec["trashed_to"] = str(u.trashed_to)    # F12: 옮긴 정확한 자리
            with db.transaction():
                c.execute("UPDATE xmp_writes SET added=? WHERE id=?", (json.dumps(rec, ensure_ascii=False), r["id"]))
                if u.action == "removed_values":
                    _rechain(c, r["path"], rec.get("sha256"), u.sha256, skip_id=r["id"])
        else:
            out["failed"].append({"item_id": r["item_id"], "path": r["path"], "error": u.error})
    with db.transaction():
        c.execute("UPDATE xmp_batches SET state=? WHERE batch=?",
                  ("undone" if not out["failed"] else "undo-partial", batch))
        if not out["failed"]:
            c.execute("UPDATE face_meta SET written_batch=NULL WHERE written_batch=?", (batch,))
    db.fullfsync()
    return out
