"""T2 테스트 공용: 구조 있는 합성 이미지 · 파이프라인 실행 헬퍼 (개인 사진 없음)."""
from __future__ import annotations

import random
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter


def base_image(seed: int, size=(640, 480)) -> Image.Image:
    """seed 마다 모양이 다른, 선명한(라플라시안 분산 큼) 합성 사진: 거친 색 블록 + 잔 노이즈."""
    rnd = np.random.RandomState(seed)
    small = rnd.randint(0, 256, (6, 8, 3)).astype(np.uint8)
    im = Image.fromarray(small).resize(size, Image.BICUBIC)
    a = np.asarray(im, dtype=np.int16) + rnd.randint(-25, 26, (size[1], size[0], 3))
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def exif_bytes(taken: str | None = None, orientation: int | None = None, make: str | None = None) -> bytes:
    ex = Image.Exif()
    if orientation:
        ex[0x0112] = orientation
    if make:
        ex[0x010F] = make
    if taken:
        ifd = ex.get_ifd(0x8769)
        ifd[0x9003] = taken
        ex[0x8769] = ifd
    return ex.tobytes()


def save(img: Image.Image, path: Path, taken=None, orientation=None, make=None, fmt="JPEG") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    kw = {}
    if fmt == "JPEG":
        kw = {"quality": 92}
    ex = exif_bytes(taken, orientation, make) if (taken or orientation or make) else None
    if ex is not None and fmt in ("JPEG", "HEIF"):
        kw["exif"] = ex
    if fmt == "HEIF":
        import pillow_heif
        pillow_heif.register_heif_opener()
    img.save(path, format=fmt, **kw)


def blurred(img: Image.Image) -> Image.Image:
    return img.filter(ImageFilter.GaussianBlur(10))


def darkened(img: Image.Image, f: float = 0.04) -> Image.Image:
    return Image.fromarray((np.asarray(img, dtype=np.float32) * f).astype(np.uint8))


def tweak(img: Image.Image, seed: int = 1) -> Image.Image:
    """같은 장면을 살짝 바꾼 것(밝기 조금 + 가장자리 조금) — dHash 는 거의 같다."""
    a = np.asarray(img, dtype=np.int16) + 6
    a[:8, :8] = 255
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def pipeline(db, root, scope=None, use_vision=False, workers=1):
    """scan -> meta -> thumbs -> quality -> rebuild."""
    from phototidy import candidates
    from phototidy.scan import scan_into_db
    scan_into_db(db, str(root), scope)
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM items WHERE gone=0 ORDER BY id")]
    candidates.analyze_items(db, root, ids, workers=workers, use_vision=use_vision)
    return candidates.rebuild_groups_and_reasons(db, scope, root)


def item_id(db, rel: str) -> int:
    from phototidy.scan import nfc
    return db.conn().execute("SELECT id FROM items WHERE rel_nfc=?", (nfc(rel),)).fetchone()["id"]


def reasons_of(db, rel: str) -> dict:
    iid = item_id(db, rel)
    return {r["reason"]: r for r in db.conn().execute("SELECT * FROM reasons WHERE item_id=?", (iid,))}
