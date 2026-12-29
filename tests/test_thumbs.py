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
