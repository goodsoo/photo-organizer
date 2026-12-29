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
