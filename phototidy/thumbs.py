"""썸네일: `_organizer/thumbs/<id%256>/<id>.jpg` 긴 변 1024 한 벌(EXIF 회전 반영). 320 은 요청 시 1024 에서.

macOS 에선 HEIC·JPEG 를 ImageIO(CGImageSourceCreateThumbnailAtIndex)로 축소 디코딩해 바로 JPEG 로 쓴다
(pillow-heif 전체 디코딩 대비 수 배 빠름, F7). 실패하거나 macOS 가 아니면 Pillow 경로:
HEIC = pillow-heif(Image.open), JPEG = draft(디코딩 단계 축소). 동영상·RAW 단독은 회색 자리표시.
"""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image, ImageDraw, ImageOps

from . import config
from .common import (abs_path, cancelled, ensure_tables, mark_step, pending_items, pool_map)

_heif_ready = False

# ImageIO 빠른 경로 대상(알파 없는 사진 형식만 — PNG 등은 Pillow 로 흰 바탕 합성)
_IMAGEIO_EXTS = frozenset({".heic", ".heif", ".hif", ".jpg", ".jpeg"})
_IMAGEIO_QUALITY = 0.7                  # Pillow quality=85 의 약 1.2배 크기(F7 측정, 0.82 면 약 1.4배)
_imageio_ok: bool | None = None         # None = 아직 import 시도 전, False = 쓸 수 없음


def _init_heif() -> None:
    global _heif_ready
    if not _heif_ready:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:                                   # noqa: BLE001
            pass
        _heif_ready = True


def thumb_path(root, item_id: int) -> Path:
    return Path(root) / config.ORGANIZER_DIRNAME / "thumbs" / str(item_id % 256) / f"{item_id}.jpg"


def _flatten(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im.convert("RGB")


def decode_thumb(src: str, edge: int = config.THUMB_LONG_EDGE) -> Image.Image:
    """원본을 읽어 회전 적용된 RGB 이미지(긴 변 ≤ edge)로."""
    _init_heif()
    with Image.open(src) as im:
        if im.format == "JPEG":
            im.draft("RGB", (edge, edge))
        im.load()
        im = ImageOps.exif_transpose(im)
        im.thumbnail((edge, edge))
        return _flatten(im)


def _imageio_available() -> bool:
    """macOS + pyobjc Quartz 가 있을 때만. 워커 프로세스(spawn)에서 처음 부를 때 import 한다."""
    global _imageio_ok
    if _imageio_ok is None:
        _imageio_ok = False
        if sys.platform == "darwin":
            try:
                import objc                                 # noqa: F401
                import Quartz                               # noqa: F401
                _imageio_ok = True
            except Exception:                               # noqa: BLE001
                pass
    return _imageio_ok


def imageio_thumb_to_jpeg(src: str, dst: str, edge: int = config.THUMB_LONG_EDGE) -> bool:
    """ImageIO 축소본을 dst 에 쓴다(상세는 _imageio_thumb). 예외가 나도 `.tmp` 는 남기지 않는다(F8)."""
    try:
        return _imageio_thumb(src, dst, edge)
    finally:
        try:
            os.unlink(dst + ".tmp")                         # 성공 땐 이미 replace 로 없음
        except OSError:
            pass


def _imageio_thumb(src: str, dst: str, edge: int) -> bool:
    """ImageIO 로 회전 반영된 축소본(긴 변 ≤ edge, 확대 안 함)을 만들어 dst 에 JPEG 로 쓴다.
    성공하면 True, 못 하면 False(dst 는 건드리지 않음 — 호출자가 Pillow 로 폴백)."""
    if not _imageio_available():
        return False
    import objc
    import Quartz
    from Foundation import NSURL
    tmp = dst + ".tmp"
    with objc.autorelease_pool():
        url = NSURL.fileURLWithPath_(src)
        isrc = Quartz.CGImageSourceCreateWithURL(url, {Quartz.kCGImageSourceShouldCache: False})
        if isrc is None or Quartz.CGImageSourceGetCount(isrc) < 1:
            return False
        props = Quartz.CGImageSourceCopyPropertiesAtIndex(isrc, 0, None) or {}
        w = int(props.get(Quartz.kCGImagePropertyPixelWidth) or 0)
        h = int(props.get(Quartz.kCGImagePropertyPixelHeight) or 0)
        if w <= 0 or h <= 0:
            return False
        opts = {
            Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Quartz.kCGImageSourceThumbnailMaxPixelSize: min(edge, max(w, h)),   # 작은 원본은 확대 안 함
            Quartz.kCGImageSourceCreateThumbnailWithTransform: True,            # EXIF 회전 반영
            Quartz.kCGImageSourceShouldCacheImmediately: True,
        }
        img = Quartz.CGImageSourceCreateThumbnailAtIndex(isrc, 0, opts)
        if img is None:
            return False
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        out = Quartz.CGImageDestinationCreateWithURL(NSURL.fileURLWithPath_(tmp), "public.jpeg", 1, None)
        if out is None:
            return False
        Quartz.CGImageDestinationAddImage(
            out, img, {Quartz.kCGImageDestinationLossyCompressionQuality: _IMAGEIO_QUALITY})
        if not Quartz.CGImageDestinationFinalize(out):
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
    os.replace(tmp, dst)
    return True


def placeholder(ext: str, size=(640, 480)) -> Image.Image:
    im = Image.new("RGB", size, (128, 128, 128))
    d = ImageDraw.Draw(im)
    text = ext.lstrip(".").upper() or "FILE"
    try:
        font = ImageFont_load(96)
        box = d.textbbox((0, 0), text, font=font)
        d.text(((size[0] - (box[2] - box[0])) / 2 - box[0], (size[1] - (box[3] - box[1])) / 2 - box[1]),
               text, fill=(235, 235, 235), font=font)
    except Exception:                                       # noqa: BLE001
        d.text((size[0] // 2 - 20, size[1] // 2), text, fill=(235, 235, 235))
    return im


def ImageFont_load(size: int):
    from PIL import ImageFont
    return ImageFont.load_default(size=size)


def _save_jpeg(im: Image.Image, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".tmp"
    im.save(tmp, format="JPEG", quality=config.THUMB_JPEG_QUALITY)
    os.replace(tmp, dst)


def thumb_job(job: tuple) -> tuple:
    """(item_id, src, dst, ext, kind) -> (item_id, status). status: ok | placeholder | missing | error:<msg>.
    프로세스 풀에서 호출되므로 picklable 한 모듈 최상위 함수."""
    item_id, src, dst, ext, kind = job
    try:
        if kind != "photo":
            if not os.path.exists(src):
                return item_id, "missing"
            _save_jpeg(placeholder(ext), dst)
            return item_id, "placeholder"
        if ext.lower() in _IMAGEIO_EXTS:
            try:
                if imageio_thumb_to_jpeg(src, dst):
                    return item_id, "ok"
            except Exception:                               # noqa: BLE001  ImageIO 실패 → Pillow
                pass
        im = decode_thumb(src)
        _save_jpeg(im, dst)
        return item_id, "ok"
    except FileNotFoundError:
        return item_id, "missing"
    except Exception as e:                                  # noqa: BLE001
        return item_id, f"error:{type(e).__name__}: {e}"


def run_thumbs(db, root, item_ids: Iterable[int] | None = None,
               progress: Callable[[int, int], None] | None = None, cancel=None,
               workers: int = config.DECODE_WORKERS) -> dict:
    ensure_tables(db)
    rows = pending_items(db, config.STEP_THUMB, item_ids)
    summary = {"done": 0, "gone": 0, "errors": []}
    total = len(rows)
    jobs = []
    for r in rows:
        dst = thumb_path(root, r["id"])
        jobs.append((r["id"], abs_path(root, r["rel"]), str(dst), r["ext"], r["kind"]))
    n = 0
    with db.batch() as b:
        c = db.conn()
        for item_id, status in pool_map(thumb_job, jobs, workers, cancel):
            n += 1
            if status in ("ok", "placeholder"):
                mark_step(c, item_id, config.STEP_THUMB)
                summary["done"] += 1
            elif status == "missing":
                c.execute("UPDATE items SET gone=1 WHERE id=?", (item_id,))
                summary["gone"] += 1
            else:
                summary["errors"].append((item_id, status))
            b.tick()
            if progress:
                progress(n, total)
    return summary


def make_small(root, item_id: int, edge: int = config.THUMB_SMALL_EDGE) -> bytes | None:
    """요청 시 1024 썸네일에서 작은 JPEG 바이트를 만든다. 썸네일이 없으면 None."""
    p = thumb_path(root, item_id)
    if not p.is_file():
        return None
    with Image.open(p) as im:
        im.load()
        im.thumbnail((edge, edge))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=config.THUMB_JPEG_QUALITY)
        return buf.getvalue()
