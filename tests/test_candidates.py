import json

import pytest

from phototidy import applevision, candidates, config
from tests.conftest import XMP_OSXPHOTOS
from tests.t2util import base_image, blurred, item_id, pipeline, reasons_of, save

XMP_NO_RATING = XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", "")
XMP_KEYWORDS_ONLY = (XMP_NO_RATING
                     .replace('<Iptc4xmpExt:PersonInImage><rdf:Bag><rdf:li>홍길동</rdf:li></rdf:Bag></Iptc4xmpExt:PersonInImage>', "")
                     .replace("mwg-rs:Regions", "mwg-rs:Regionz"))


def put_same(root, rels, seed=1, **kw):
    img = base_image(seed)
    first = root / rels[0]
    save(img, first, **kw)
    for r in rels[1:]:
        (root / r).parent.mkdir(parents=True, exist_ok=True)
        (root / r).write_bytes(first.read_bytes())


def dup_rep(db):
    g = db.conn().execute("SELECT best FROM groups WHERE kind='dup'").fetchone()
    return db.conn().execute("SELECT rel FROM items WHERE id=?", (g["best"],)).fetchone()["rel"]


SCOPE = ["2025", "_albums"]


def test_rep_rank_clean_folder_beats_albums_and_misc(db, root):
    put_same(root, ["_albums/a.jpg", "2025/misc/a.jpg", "2025/20250301_trip/a.jpg"])
    pipeline(db, root, SCOPE)
    assert dup_rep(db) == "2025/20250301_trip/a.jpg"
    assert "dup" in reasons_of(db, "_albums/a.jpg") and "dup" in reasons_of(db, "2025/misc/a.jpg")
    assert not reasons_of(db, "2025/20250301_trip/a.jpg")


def test_rep_rank_albums_last_then_older_then_path(db, root):
    import os
    put_same(root, ["_albums/a.jpg", "2025/x/a.jpg", "2025/y/a.jpg"])
    os.utime(root / "2025/y/a.jpg", (1, 1))                    # y 가 더 오래됨
    pipeline(db, root, SCOPE)
    assert dup_rep(db) == "2025/y/a.jpg"


def test_rep_rank_more_companions(db, root):
    put_same(root, ["2025/x/a.jpg", "2025/y/a.jpg"])
    (root / "2025/y/a.jpg.xmp").write_text("<x/>", "utf-8")    # 동반 파일 +1 (정보 없음)
    pipeline(db, root, SCOPE)
    assert dup_rep(db) == "2025/y/a.jpg"


def test_rep_rank_info_beats_clean_folder(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    (root / "2025/misc/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")      # 인물·GPS 없이 키워드·인물 있음
    pipeline(db, root, SCOPE)
    assert dup_rep(db) == "2025/misc/a.jpg"
    r = reasons_of(db, "2025/20250301_trip/a.jpg")["dup"]
    assert json.loads(r["detail"])["rep"] == item_id(db, "2025/misc/a.jpg")


def test_trash_copy_ignored(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/_휴지통/a.jpg"])
    pipeline(db, root, SCOPE)
    assert db.conn().execute("SELECT COUNT(*) n FROM groups WHERE kind='dup'").fetchone()["n"] == 0
    assert not reasons_of(db, "2025/20250301_trip/a.jpg")


def test_info_only_here_flag_and_not_sure(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    (root / "2025/20250301_trip/a.jpg.xmp").write_text(XMP_KEYWORDS_ONLY, "utf-8")
    (root / "2025/misc/a.jpg.xmp").write_text(XMP_NO_RATING, "utf-8")      # 인물 있음
    pipeline(db, root, SCOPE)
    assert dup_rep(db) == "2025/20250301_trip/a.jpg"
    r = reasons_of(db, "2025/misc/a.jpg")["dup"]
    d = json.loads(r["detail"])
    assert d.get("info_only_here") == 1 and d.get("named") == 1
    assert not candidates.sure_from("dup", r["score"], d)


def test_protected_excluded_from_candidates(db, root):
    y = root / "2025"
    save(blurred(base_image(1)), y / "fav.jpg")
    (y / "fav.jpg.xmp").write_text(XMP_OSXPHOTOS, "utf-8")                 # Rating 5
    save(blurred(base_image(2)), y / "bad.jpg")
    (y / "bad.jpg.xmp").write_text("<<<broken", "utf-8")
    save(blurred(base_image(3)), y / "ok.jpg")
    pipeline(db, root)
    assert not reasons_of(db, "2025/fav.jpg")
    assert not reasons_of(db, "2025/bad.jpg")
    assert "blurry" in reasons_of(db, "2025/ok.jpg")


def test_five_star_copy_is_rep_and_never_candidate(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    (root / "2025/misc/a.jpg.xmp").write_text(XMP_OSXPHOTOS, "utf-8")
    pipeline(db, root, SCOPE)
    assert dup_rep(db) == "2025/misc/a.jpg"
    assert not reasons_of(db, "2025/misc/a.jpg")


def test_sure_rules():
    s = candidates.sure_from
    assert s("dup", 1.0, {})
    assert not s("dup", 1.0, {"info": 1})
    assert not s("dup", 1.0, {}, named_face=True)
    assert s("screenshot", 0.8, {}) and not s("screenshot", 0.79, {})
    assert not s("screenshot", 0.9, {"named": 1})
    for r in ("blurry", "dark", "similar", "burst", "claude"):
        assert not s(r, 1.0, {})


def test_screenshot_heuristic_without_vision(db, root):
    from PIL import Image
    p = root / "2025" / "스크린샷 2025-03-01.png"
    save(Image.new("RGB", (390, 844), (240, 240, 240)), p, fmt="PNG")
    pipeline(db, root)
    r = reasons_of(db, "2025/스크린샷 2025-03-01.png")
    assert "screenshot" in r
    d = json.loads(r["screenshot"]["detail"])
    assert d == {"via": "name"} and r["screenshot"]["score"] < config.SCREENSHOT_SURE


def test_screenshot_from_vision_labels_and_sure():
    row = {"rel": "2025/a.png", "w": 100, "h": 100, "make": "Apple", "blur": 500.0, "bright": 120.0,
           "dark_clip": 0.0, "labels": json.dumps({"cls": {"document": 0.85, "receipt": 0.2}}), "is_utility": 1}
    out = candidates.item_reasons(row)
    assert out["screenshot"][0] == 0.85 and candidates.sure_from("screenshot", 0.85, out["screenshot"][1])
    row["labels"] = json.dumps({"cls": {"document": 0.4}})
    row["is_utility"] = 0
    assert "screenshot" not in candidates.item_reasons(row)                  # 낮은 라벨 + isUtility 아님


@pytest.mark.skipif(not applevision.available(), reason="Apple Vision 은 macOS 에서만")
def test_vision_pipeline_runs(db, root):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (390, 844), (250, 250, 250))
    d = ImageDraw.Draw(im)
    for y in range(40, 800, 40):
        d.rectangle([20, y, 370, y + 22], fill=(60, 60, 60))
    save(im, root / "2025" / "doc.png", fmt="PNG")
    pipeline(db, root, use_vision=True)
    q = db.conn().execute("SELECT labels FROM quality").fetchone()
    if q["labels"] is None:
        pytest.skip("Vision 결과 없음")
    assert "cls" in json.loads(q["labels"])


def test_list_candidates_order_pages_scope_decisions(db, root):
    y = root / "2025"
    for i in range(65):
        save(blurred(base_image(i)), y / f"b{i:02d}.jpg")
    save(blurred(base_image(100)), root / "2024" / "other.jpg")
    pipeline(db, root)                                                     # 전체 루트
    res = candidates.list_candidates(db, ["2025"])
    assert res["total"] == 65 and res["pages"] == 2 and len(res["items"]) == 60
    scores = [e["score"] for e in res["items"]]
    assert scores == sorted(scores, reverse=True)
    assert all(e["rel"].startswith("2025/") for e in res["items"])          # 이번 세션 범위만
    assert res["reasons"] == [{"reason": "blurry", "count": 65}]
    p2 = candidates.list_candidates(db, ["2025"], page=2)
    assert len(p2["items"]) == 5
    iid = res["items"][0]["id"]
    db.set_decision(iid, "drop")
    again = candidates.list_candidates(db, ["2025"])
    assert again["items"][0]["decision"] == "drop" and again["items"][1]["decision"] == "undecided"
    assert candidates.list_candidates(db, ["2025"], sure=True)["total"] == 0   # 흐림은 확실 아님
    assert candidates.list_candidates(db, ["2025"], reason="dark")["total"] == 0
    assert candidates.count_candidates(db, ["2025"]) == {"candidates": 65, "decided_drop": 1}


def test_moved_items_leave_candidates(db, root):
    save(blurred(base_image(1)), root / "2025" / "a.jpg")
    pipeline(db, root)
    iid = item_id(db, "2025/a.jpg")
    with db.transaction() as c:
        c.execute("INSERT INTO moves(batch,item_id,src,dst,state,at) VALUES('b',?,?,?,?,0)",
                  (iid, "x", "y", "done"))
    assert candidates.list_candidates(db, None)["total"] == 0


def test_sure_filter_and_groups_api(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg", "2025/misc2/a.jpg"])
    pipeline(db, root, SCOPE)
    res = candidates.list_candidates(db, SCOPE, reason="dup", sure=True)
    assert res["total"] == 2 and all(e["reasons"][0]["sure"] for e in res["items"])
    gid = res["items"][0]["group_id"]
    g = candidates.get_group(db, gid)
    assert g["kind"] == "dup" and len(g["members"]) == 3
    assert [m["is_best"] for m in g["members"]].count(True) == 1
    assert candidates.get_group(db, 99999) is None


def test_group_ids_stable_across_rebuild_and_claude_reason_kept(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg"])
    pipeline(db, root, SCOPE)
    gid = db.conn().execute("SELECT id FROM groups WHERE kind='dup'").fetchone()["id"]
    iid = item_id(db, "2025/misc/a.jpg")
    with db.transaction() as c:
        c.execute("INSERT INTO reasons(item_id, reason, score, detail) VALUES(?,?,?,?)", (iid, "claude", 0.9, "{}"))
    candidates.rebuild_groups_and_reasons(db, SCOPE, root)
    assert db.conn().execute("SELECT id FROM groups WHERE kind='dup'").fetchone()["id"] == gid
    assert "claude" in reasons_of(db, "2025/misc/a.jpg")


def test_steps_skip_on_rerun(db, root):
    save(base_image(1), root / "2025" / "a.jpg")
    pipeline(db, root)
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM items")]
    out = candidates.analyze_items(db, root, ids, workers=1, use_vision=False)
    assert out["meta"]["done"] == 0 and out["thumbs"]["done"] == 0 and out["quality"]["done"] == 0


# ---------------------------------------------------------------- F2: 별점·성능


def test_rep_rank_rating_beats_info():
    base = {"has_info": False, "live": False, "folder": "2025/x", "ncomp": 0, "mtime": 1, "rel_nfc": "a"}
    five = dict(base, rating=5)
    rated = dict(base, rating=3)
    info = dict(base, rating=None, has_info=True)
    plain = dict(base, rating=0)
    ordered = sorted([plain, info, rated, five], key=candidates.rep_rank_key)
    assert ordered == [five, rated, info, plain]


def test_rating_1_to_4_not_sure():
    assert candidates.sure_from("dup", 1.0, {}) is True
    assert candidates.sure_from("dup", 1.0, {}, rating=3) is False
    assert candidates.sure_from("screenshot", 0.95, {}, rating=1) is False
    assert candidates.sure_from("dup", 1.0, {}, rating=None) is True


def test_rated_item_not_sure_in_list(db, root):
    put_same(root, ["2025/20250301_trip/a.jpg", "2025/misc/a.jpg", "2025/misc2/a.jpg"])
    pipeline(db, root, SCOPE)
    iid = item_id(db, "2025/misc/a.jpg")
    with db.transaction() as c:
        c.execute("UPDATE items SET rating=3 WHERE id=?", (iid,))
    res = candidates.list_candidates(db, SCOPE, reason="dup", sure=True)
    assert res["total"] == 1 and res["items"][0]["id"] != iid
    allr = candidates.list_candidates(db, SCOPE, reason="dup")
    flags = {e["id"]: e["reasons"][0]["sure"] for e in allr["items"]}
    assert flags[iid] is False and list(flags.values()).count(True) == 1


def test_list_candidates_fast_on_20k(db):
    import time
    n = 20000
    with db.transaction() as c:
        c.executemany("INSERT INTO items(id,rel,rel_nfc,folder,size,mtime,ext,kind,first_seen,last_seen,rating) "
                      "VALUES(?,?,?,?,?,?,'.jpg','photo',0,0,?)",
                      [(i, f"2025/f{i % 50}/{i}.jpg", f"2025/f{i % 50}/{i}.jpg", f"2025/f{i % 50}", 1000, 1,
                        (i % 7 == 0) and 2 or None) for i in range(1, n + 1)])
        c.executemany("INSERT INTO reasons(item_id,reason,score,detail) VALUES(?,?,?,?)",
                      [(i, "dup" if i % 2 else "blurry", (i % 997) / 997, json.dumps({"g": i})) for i in range(1, n + 1)])
        c.executemany("INSERT INTO faces(item_id,source,state,person_id) VALUES(?,'xmp','confirmed',NULL)",
                      [(i,) for i in range(1, n + 1, 3)])
    t = time.perf_counter()
    res = candidates.list_candidates(db, ["2025"], page=3)
    dt = time.perf_counter() - t
    print(f"list_candidates 20k page: {dt:.3f}s")
    assert res["total"] == n and len(res["items"]) == config.CANDIDATE_PAGE and dt < 1.0
    t = time.perf_counter()
    cnt = candidates.count_candidates(db, ["2025"])
    assert cnt == {"candidates": n, "decided_drop": 0} and time.perf_counter() - t < 1.0
    assert candidates.list_candidates(db, ["2025"], sure=True)["total"] > 0


# ---------------------------------------------------------------- F4 리뷰 후속


def test_very_dark_is_candidate_regardless_of_clip():
    base = {"rel": "2025/a.jpg", "w": 100, "h": 100, "make": "Apple", "blur": 500.0, "labels": None}
    out = candidates.item_reasons(dict(base, bright=config.DARK_VERY_BRIGHT_MAX - 1, dark_clip=0.1))
    assert "dark" in out and 0.0 < out["dark"][0] <= 1.0 and out["dark"][1]["clip"] == 0.1
    # 경계 위(15~25)는 예전처럼 클립 비율이 높아야 함
    assert "dark" not in candidates.item_reasons(dict(base, bright=config.DARK_VERY_BRIGHT_MAX + 1, dark_clip=0.1))
    assert "dark" in candidates.item_reasons(dict(base, bright=config.DARK_VERY_BRIGHT_MAX + 1, dark_clip=0.9))
    # 클립 값이 없어도 아주 어두우면 후보
    assert "dark" in candidates.item_reasons(dict(base, bright=5.0, dark_clip=None, blur=None) | {"blur": 500.0})


def test_broken_detail_json_does_not_break_listing(db, root):
    save(blurred(base_image(1)), root / "2025" / "a.jpg")
    pipeline(db, root)
    iid = item_id(db, "2025/a.jpg")
    with db.transaction() as c:
        c.execute("INSERT INTO reasons(item_id, reason, score, detail) VALUES(?,?,?,?)",
                  (iid, "dup", 1.0, "{broken"))
    res = candidates.list_candidates(db, None, reason="dup")
    assert res["total"] == 1 and res["items"][0]["id"] == iid
    assert candidates.list_candidates(db, None, sure=True)["total"] == 1
    assert candidates.count_candidates(db, None)["candidates"] == 1
