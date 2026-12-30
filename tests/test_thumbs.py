import io

from PIL import Image

from phototidy import config, thumbs
from phototidy.scan import scan_into_db
from tests.conftest import touch
from tests.t2util import base_image, item_id, save


def _run(db, root, workers=1):
    scan_into_db(db, str(root))
    return thumbs.run_thumbs(db, root, workers=workers)


def test_path_layout_and_long_edge(db, root):
    save(base_image(1, (2000, 1000)), root / "2025" / "a.jpg")
    _run(db, root)
    iid = item_id(db, "2025/a.jpg")
    p = thumbs.thumb_path(root, iid)
    assert p == root / "_organizer" / "thumbs" / str(iid % 256) / f"{iid}.jpg"
    assert Image.open(p).size == (1024, 512)


def test_small_image_not_upscaled(db, root):
    save(base_image(1, (300, 200)), root / "2025" / "a.jpg")
    _run(db, root)
    assert Image.open(thumbs.thumb_path(root, item_id(db, "2025/a.jpg"))).size == (300, 200)


def test_exif_rotation_applied_jpeg(db, root):
    save(base_image(1, (400, 200)), root / "2025" / "r.jpg", orientation=6)    # 가로로 저장 + 90도 회전 표시
    _run(db, root)
    w, h = Image.open(thumbs.thumb_path(root, item_id(db, "2025/r.jpg"))).size
    assert (w, h) == (200, 400)


def test_exif_rotation_applied_heic(db, root):
    save(base_image(1, (400, 200)), root / "2025" / "r.heic", orientation=6, fmt="HEIF")
    _run(db, root)
    w, h = Image.open(thumbs.thumb_path(root, item_id(db, "2025/r.heic"))).size
    assert (w, h) == (200, 400)


def test_video_and_raw_placeholder(db, root):
    touch(root / "2025" / "clip.mp4", b"v")
    touch(root / "2025" / "only.dng", b"r")
    res = _run(db, root)
    assert res["done"] == 2 and not res["errors"]
    for rel in ("2025/clip.mp4", "2025/only.dng"):
        im = Image.open(thumbs.thumb_path(root, item_id(db, rel))).convert("RGB")
        assert im.getpixel((2, 2))[0] in range(120, 136)         # 회색 바탕


def test_make_small_and_steps_skip(db, root):
    save(base_image(1, (2000, 1000)), root / "2025" / "a.jpg")
    _run(db, root)
    iid = item_id(db, "2025/a.jpg")
    im = Image.open(io.BytesIO(thumbs.make_small(root, iid)))
    assert max(im.size) == config.THUMB_SMALL_EDGE
    assert thumbs.make_small(root, 99999) is None
    assert thumbs.run_thumbs(db, root)["done"] == 0


def test_process_pool(db, root):
    for i in range(4):
        save(base_image(i, (800, 600)), root / "2025" / f"p{i}.jpg")
    res = _run(db, root, workers=2)
    assert res["done"] == 4


def test_missing_source_marks_gone(db, root):
    save(base_image(1), root / "2025" / "a.jpg")
    scan_into_db(db, str(root))
    (root / "2025" / "a.jpg").unlink()
    res = thumbs.run_thumbs(db, root, workers=1)
    assert res["gone"] == 1


# ---------------------------------------------------------------- F7: macOS ImageIO 빠른 경로
import sys

import numpy as np
import pytest

from phototidy import quality

needs_imageio = pytest.mark.skipif(sys.platform != "darwin" or not thumbs._imageio_available(),
                                   reason="macOS ImageIO(pyobjc Quartz) 필요")


def _corner_marked(size=(400, 200)) -> Image.Image:
    """왼쪽 위 모서리만 빨간 사각형 — 회전 방향을 구별할 수 있는 합성 이미지."""
    im = Image.new("RGB", size, (30, 30, 200))
    im.paste((230, 20, 20), (0, 0, size[0] // 4, size[1] // 4))
    return im


def _red_corner(path) -> str:
    a = np.asarray(Image.open(path).convert("RGB"), dtype=np.int16)
    h, w = a.shape[:2]
    q = {"tl": a[: h // 8, : w // 8], "tr": a[: h // 8, -w // 8:],
         "bl": a[-h // 8:, : w // 8], "br": a[-h // 8:, -w // 8:]}
    return max(q, key=lambda k: float((q[k][..., 0] - q[k][..., 2]).mean()))


@needs_imageio
@pytest.mark.parametrize("fmt,ext", [("JPEG", "jpg"), ("HEIF", "heic")])
@pytest.mark.parametrize("orientation", [3, 6, 8])
def test_imageio_rotation_matches_pillow(tmp_path, fmt, ext, orientation):
    src = tmp_path / f"o{orientation}.{ext}"
    save(_corner_marked(), src, orientation=orientation, fmt=fmt)
    fast, slow = tmp_path / "fast.jpg", tmp_path / "slow.jpg"
    assert thumbs.imageio_thumb_to_jpeg(str(src), str(fast))
    thumbs._save_jpeg(thumbs.decode_thumb(str(src)), str(slow))
    assert Image.open(fast).size == Image.open(slow).size
    assert _red_corner(fast) == _red_corner(slow)


@needs_imageio
def test_imageio_long_edge_ratio_and_no_upscale(tmp_path):
    big, small = tmp_path / "big.heic", tmp_path / "small.jpg"
    save(base_image(1, (4032, 3024)), big, fmt="HEIF")
    save(base_image(2, (300, 200)), small)
    assert thumbs.imageio_thumb_to_jpeg(str(big), str(tmp_path / "b.jpg"))
    assert thumbs.imageio_thumb_to_jpeg(str(small), str(tmp_path / "s.jpg"))
    assert Image.open(tmp_path / "b.jpg").size == (1024, 768)
    assert Image.open(tmp_path / "s.jpg").size == (300, 200)


@needs_imageio
def test_thumb_job_uses_imageio(db, root, monkeypatch):
    save(base_image(1, (2000, 1000)), root / "2025" / "a.heic", fmt="HEIF")
    monkeypatch.setattr(thumbs, "decode_thumb", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Pillow 경로")))
    res = _run(db, root)
    assert res["done"] == 1 and not res["errors"]
    assert Image.open(thumbs.thumb_path(root, item_id(db, "2025/a.heic"))).size == (1024, 512)


def test_imageio_unavailable_falls_back(db, root, monkeypatch):
    monkeypatch.setattr(thumbs, "_imageio_ok", False)
    save(base_image(1, (400, 200)), root / "2025" / "r.heic", orientation=6, fmt="HEIF")
    res = _run(db, root)
    assert res["done"] == 1
    assert Image.open(thumbs.thumb_path(root, item_id(db, "2025/r.heic"))).size == (200, 400)


def test_imageio_error_falls_back(db, root, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(thumbs, "imageio_thumb_to_jpeg", boom)
    save(base_image(1, (2000, 1000)), root / "2025" / "a.jpg")
    assert _run(db, root)["done"] == 1


@needs_imageio
def test_imageio_process_pool(db, root):
    for i in range(4):
        save(base_image(i, (1600, 1200)), root / "2025" / f"p{i}.heic", fmt="HEIF")
    res = _run(db, root, workers=2)
    assert res["done"] == 4 and not res["errors"]


def _scene(seed: int, size=(4032, 3024)) -> Image.Image:
    """선·원이 섞인 구조 있는 합성 장면(픽셀 노이즈보다 실제 사진의 경계에 가깝다)."""
    import random
    from PIL import ImageDraw
    rnd = random.Random(seed)
    im = Image.new("RGB", size, (120, 140, 160))
    d = ImageDraw.Draw(im)
    for _ in range(400):
        x, y, s = rnd.randrange(size[0]), rnd.randrange(size[1]), rnd.randrange(20, 400)
        c = tuple(rnd.randrange(256) for _ in range(3))
        if rnd.random() < .5:
            d.ellipse((x, y, x + s, y + s), fill=c)
        else:
            d.line((x, y, x + rnd.randrange(-600, 600), y + rnd.randrange(-600, 600)), fill=c, width=rnd.randrange(2, 30))
    return im


@needs_imageio
@pytest.mark.parametrize("fmt,ext", [("JPEG", "jpg"), ("HEIF", "heic")])
@pytest.mark.parametrize("radius", [8, 12])          # 흐림 점수가 판정 경계(10~30) 근처에 오는 정도
def test_imageio_blur_score_close_to_pillow(tmp_path, fmt, ext, radius):
    from PIL import ImageFilter
    src = tmp_path / f"q.{ext}"
    save(_scene(5).filter(ImageFilter.GaussianBlur(radius)), src, fmt=fmt)
    fast, slow = tmp_path / "f.jpg", tmp_path / "s.jpg"
    assert thumbs.imageio_thumb_to_jpeg(str(src), str(fast))
    thumbs._save_jpeg(thumbs.decode_thumb(str(src)), str(slow))
    bf = quality.blur_score(quality.load_gray(str(fast)))
    bs = quality.blur_score(quality.load_gray(str(slow)))
    assert abs(bf - bs) <= 0.15 * bs, (bf, bs)
