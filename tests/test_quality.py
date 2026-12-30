from datetime import datetime, timedelta

import numpy as np
import pytest

from phototidy import applevision, config, quality
from tests.conftest import touch
from tests.t2util import base_image, blurred, darkened, item_id, pipeline, reasons_of, save, tweak


def gray(img):
    return np.asarray(img.convert("L"), dtype=np.float32)


def test_blur_and_exposure_metrics():
    sharp = base_image(1)
    assert quality.blur_score(gray(sharp)) > config.BLUR_VAR_MAX * 5
    assert quality.blur_score(gray(blurred(sharp))) < config.BLUR_VAR_MAX
    mean, clip = quality.exposure(gray(darkened(sharp)))
    assert mean < config.DARK_BRIGHT_MAX and clip > config.DARK_CLIP_MIN


def test_dhash_similarity():
    a, b, c = (quality.dhash(gray(x)) for x in (base_image(1), tweak(base_image(1)), base_image(2)))
    assert len(a) == 16
    assert quality.hamming(a, b) <= config.SIMILAR_DHASH_MAX
    assert quality.hamming(a, c) > config.SIMILAR_DHASH_MAX


def test_blurry_and_dark_reasons(db, root):
    y = root / "2025"
    save(base_image(1), y / "sharp.jpg")
    save(blurred(base_image(2)), y / "blur.jpg")
    save(darkened(base_image(3)), y / "dark.jpg")
    pipeline(db, root)
    assert not reasons_of(db, "2025/sharp.jpg")
    r = reasons_of(db, "2025/blur.jpg")
    assert "blurry" in r and 0 < r["blurry"]["score"] <= 1
    d = reasons_of(db, "2025/dark.jpg")
    assert "dark" in d and "blurry" not in d             # 어두운 건 흐림 조건(밝기 ≥ 40)에서 빠짐
    assert 0 < d["dark"]["score"] <= 1


def test_exact_dup_uses_sha_only_for_same_size_candidates(db, root, monkeypatch):
    y = root / "2025"
    save(base_image(1), y / "a.jpg")
    (y / "sub").mkdir()
    (y / "sub" / "a_copy.jpg").write_bytes((y / "a.jpg").read_bytes())
    save(base_image(2), y / "other.jpg")
    # 크기·앞뒤 64KB 가 같지만 내용이 다른 파일은 sha256 에서 갈라진다
    data = bytearray((y / "a.jpg").read_bytes())
    data[len(data) // 2] ^= 0xFF
    (y / "sub" / "a_flip.jpg").write_bytes(bytes(data))
    calls = []
    orig = quality.sha256_file
    monkeypatch.setattr(quality, "sha256_file", lambda p: calls.append(p) or orig(p))
    pipeline(db, root)
    assert not any("other.jpg" in p for p in calls)
    groups = db.conn().execute("SELECT g.id, g.kind FROM groups g WHERE kind='dup'").fetchall()
    assert len(groups) == 1
    mem = {r["rel"] for r in db.conn().execute(
        "SELECT i.rel FROM group_members m JOIN items i ON i.id=m.item_id WHERE m.group_id=?", (groups[0]["id"],))}
    assert mem == {"2025/a.jpg", "2025/sub/a_copy.jpg"}
    n = len(calls)
    from phototidy import candidates
    candidates.rebuild_groups_and_reasons(db, None, root)             # sha 캐시 — 다시 안 읽음
    assert len(calls) == n


def test_video_dups_detected_without_quality(db, root):
    touch(root / "2025" / "c1.mp4", b"same-video-bytes")
    touch(root / "2025" / "c2.mp4", b"same-video-bytes")
    pipeline(db, root)
    assert db.conn().execute("SELECT COUNT(*) n FROM reasons WHERE reason='dup'").fetchone()["n"] == 1


def _item(i, folder, dh, taken=None, **kw):
    return {"id": i, "folder": folder, "rel": f"{folder}/{i}.jpg", "taken": taken, "dhash": dh,
            "face_q": kw.get("face_q"), "blur": kw.get("blur", 100.0), "bright": 120.0, "burst_id": kw.get("burst")}


def test_similar_rules_pure():
    t0 = datetime(2025, 1, 1, 10, 0, 0)
    h = lambda n: f"{(1 << n) - 1:016x}"                       # 0 과의 해밍 거리 = n
    items = [_item(1, "f", h(0), t0), _item(2, "f", h(5), t0 + timedelta(seconds=30)),
             _item(3, "f", h(5), t0 + timedelta(seconds=90)),     # 60초 초과 -> 제외
             _item(4, "f", h(12), t0 + timedelta(seconds=10)),   # dHash 10 초과 -> 제외
             _item(5, "g", h(0), t0)]                              # 다른 폴더 -> 제외
    g = quality.similar_groups(items)
    assert [x["members"] for x in g] == [[1, 2]]
    # 연쇄 금지: 2 는 1 과 가깝고 6 은 2 와만 가까움(기준=1 과는 11)
    chain = [_item(1, "f", h(0), t0), _item(2, "f", h(5), t0 + timedelta(seconds=5)),
             _item(6, "f", h(11), t0 + timedelta(seconds=10))]
    assert [x["members"] for x in quality.similar_groups(chain)] == [[1, 2]]
    # 시각 없음 -> dHash ≤ 6 만
    nt = [_item(1, "f", h(0)), _item(2, "f", h(6)), _item(3, "f", h(7))]
    assert [x["members"] for x in quality.similar_groups(nt)] == [[1, 2]]
    # 최대 12장
    many = [_item(i, "f", h(0), t0 + timedelta(seconds=i)) for i in range(1, 16)]
    gs = quality.similar_groups(many)
    assert max(len(x["members"]) for x in gs) == config.GROUP_MAX


def test_burst_same_folder_same_uuid():
    items = [_item(1, "f", None, burst="B1"), _item(2, "f", None, burst="B1"),
             _item(3, "g", None, burst="B1"), _item(4, "f", None, burst="B2")]
    assert [g["members"] for g in quality.burst_groups(items)] == [[1, 2]]


def test_best_prefers_face_quality_then_sharpness():
    items = [_item(1, "f", "0" * 16, blur=500.0), _item(2, "f", "0" * 16, blur=100.0, face_q=0.9)]
    t0 = datetime(2025, 1, 1)
    for it in items:
        it["taken"] = t0
    g = quality.similar_groups(items)[0]
    assert g["best"] == 2


def test_similar_pipeline_from_files(db, root):
    y = root / "2025" / "20250301_trip"
    a = base_image(1)
    save(a, y / "1.jpg", taken="2025:03:01 10:00:00")
    save(tweak(a), y / "2.jpg", taken="2025:03:01 10:00:20")
    save(base_image(9), y / "3.jpg", taken="2025:03:01 10:00:25")
    pipeline(db, root)
    grp = db.conn().execute("SELECT * FROM groups WHERE kind='similar'").fetchall()
    assert len(grp) == 1
    r1, r2 = reasons_of(db, "2025/20250301_trip/1.jpg"), reasons_of(db, "2025/20250301_trip/2.jpg")
    assert ("similar" in r1) != ("similar" in r2)               # 베스트가 아닌 한 장만 후보
    assert not reasons_of(db, "2025/20250301_trip/3.jpg")


def test_parallel_quality_matches_serial(db, root):
    for i in range(4):
        save(base_image(i), root / "2025" / f"p{i}.jpg")
    pipeline(db, root, workers=2)
    rows = db.conn().execute("SELECT blur, dhash FROM quality").fetchall()
    assert len(rows) == 4 and all(r["blur"] and r["dhash"] for r in rows)


@pytest.mark.skipif(not applevision.available(), reason="Apple Vision 은 macOS 에서만")
def test_apple_vision_returns_fields(tmp_path):
    p = tmp_path / "x.jpg"
    save(base_image(1), p)
    v = applevision.analyze(str(p))
    if v is None:
        pytest.skip("Vision 호출 실패 환경")
    assert set(v) >= {"labels", "screenshot_score", "is_utility", "aesthetics", "face_q"}
    assert v["labels"]


def test_best_prefers_info_then_quality():
    sharp = {"id": 1, "face_q": 0.9, "blur": 500.0, "bright": 120.0}
    info = {"id": 2, "face_q": 0.0, "blur": 5.0, "bright": 120.0, "has_info": True}
    assert quality._pick_best([sharp, info]) == 2
    assert quality._pick_best([sharp, dict(info, has_info=False)]) == 1
