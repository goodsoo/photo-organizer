"""faces.py 테스트 — 공개 초상 샘플(모델 사본이 있을 때만) + 가짜 엔진(모델 없이 로직)."""
from __future__ import annotations

import json
import os
import shutil
import unicodedata
import zipfile
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from phototidy import config, faces, xmp
from phototidy.scan import scan_into_db
from tests.conftest import make_image

SPIKE = Path(os.environ.get(
    "PHOTOTIDY_SPIKE",
    "/private/tmp/claude-501/-Users-angel-Library-Mobile-Documents-com-apple-CloudDocs-brain/"
    "3bf8ce34-2caf-4c04-bf18-3bcfe908fb1d/scratchpad/spike"))
MODELS = SPIKE / "models"
SAMPLES = SPIKE / "downloads" / "faces"
HAVE_MODEL = faces.model_ready(models_root=MODELS) and SAMPLES.is_dir()
needs_model = pytest.mark.skipif(not HAVE_MODEL, reason="모델 사본·공개 샘플 없음")


def xmp_with_regions(regions: list[tuple[str, list[float]]]) -> str:
    """osxphotos 형식 사이드카(PersonInImage + mwg-rs Regions). regions = [(이름, [x0,y0,x1,y1])]."""
    lis, names = [], []
    for name, (x0, y0, x1, y1) in regions:
        x, y, w, h = (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0
        lis.append(f"""<rdf:li rdf:parseType="Resource">
      <mwg-rs:Area stArea:h="{h:.6f}" stArea:w="{w:.6f}" stArea:x="{x:.6f}" stArea:y="{y:.6f}" stArea:unit="normalized"/>
      <mwg-rs:Name>{name}</mwg-rs:Name>
      <mwg-rs:Rotation>0.0</mwg-rs:Rotation>
      <mwg-rs:Type>Face</mwg-rs:Type>
    </rdf:li>""")
        names.append(f"<rdf:li>{name}</rdf:li>")
    return f"""<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 5.4.0">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
     xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/"
     xmlns:mwg-rs="http://www.metadataworkinggroup.com/schemas/regions/"
     xmlns:stArea="http://ns.adobe.com/xmp/sType/Area#"
     xmlns:stDim="http://ns.adobe.com/xap/1.0/sType/Dimensions#">
   <Iptc4xmpExt:PersonInImage><rdf:Bag>{''.join(names)}</rdf:Bag></Iptc4xmpExt:PersonInImage>
   <mwg-rs:Regions rdf:parseType="Resource">
    <mwg-rs:RegionList><rdf:Bag>{''.join(lis)}</rdf:Bag></mwg-rs:RegionList>
   </mwg-rs:Regions>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""


# ====================================================================== 모델 없이


def test_license_lines_verbatim():
    assert faces.LICENSE_LINES[0] == ("The pretrained models provided with this library are for "
                                      "non-commercial research only")
    assert "recognition-oss-pack@insightface.ai" in faces.LICENSE_LINES[1]


def test_model_not_ready_never_builds_faceanalysis(tmp_path, monkeypatch):
    import insightface.app as ia

    def boom(*a, **k):
        raise AssertionError("모델이 없는데 FaceAnalysis 를 만들면 자동 다운로드가 일어난다")
    monkeypatch.setattr(ia, "FaceAnalysis", boom)
    assert faces.model_dir(tmp_path) == tmp_path / ".models.nosync"
    assert faces.model_ready(tmp_path) is False
    with pytest.raises(faces.ModelNotReady):
        faces.FaceEngine(tmp_path)
    assert not (tmp_path / ".models.nosync" / "models").exists()


def test_download_model_uses_fetch_and_extracts(tmp_path, monkeypatch):
    def fake_fetch(url, dst, progress):
        assert url.endswith("/buffalo_l.zip")
        with zipfile.ZipFile(dst, "w") as zf:
            for f in config.FACE_MODEL_FILES + ("genderage.onnx",):
                zf.writestr(f, b"onnx")
        if progress:
            progress(4, 4)
    monkeypatch.setattr(faces, "_fetch", fake_fetch)
    seen = []
    d = faces.download_model(tmp_path, progress=lambda a, b: seen.append((a, b)))
    assert d == tmp_path / ".models.nosync" / "models" / "buffalo_l"
    assert faces.model_ready(tmp_path) and seen == [(4, 4)]
    assert not list(d.parent.glob("*.zip*"))


class FakeEngine:
    """rel(파일명) → [(정규화 박스, det, emb)]. 이미지 크기는 image_for 가 정한다."""

    def __init__(self, table):
        self.table = table
        self.current = None

    def detect(self, im):
        W, H = im.size
        out = []
        for box, det, emb in self.table.get(self.current, []):
            out.append(([box[0] * W, box[1] * H, box[2] * W, box[3] * H], det, np.asarray(emb, np.float32)))
        return out


def unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def person_emb(base: int, k: int, noise: float = 0.15, seed: int = 0):
    rng = np.random.default_rng(seed * 100 + k)
    v = np.zeros(512, np.float32)
    v[base] = 1.0
    return unit(v + rng.normal(0, noise / np.sqrt(512), 512).astype(np.float32))


@pytest.fixture
def fake_setup(root, db):
    """사진 10장: A 4장, B 3장, C 3장(이름 없음). A·B 첫 장에 xmp 이름 영역."""
    y = root / "2025"
    names = {}
    table = {}
    box = [0.3, 0.2, 0.6, 0.6]
    plan = [("A", 0, 4), ("B", 1, 3), ("C", 2, 3)]
    n = 0
    for label, base, cnt in plan:
        for k in range(cnt):
            n += 1
            fn = f"{label}_{k}.jpg"
            make_image(y / fn, n)
            table[fn] = [(box, 0.9, person_emb(base, k))]
            names[fn] = label
    (y / "A_0.jpg.xmp").write_text(xmp_with_regions([("에이", box)]), "utf-8")
    (y / "B_0.jpg.xmp").write_text(xmp_with_regions([("비", box)]), "utf-8")
    scan_into_db(db, str(root))
    eng = FakeEngine(table)

    def image_for(iid, rel):
        eng.current = Path(rel).name
        return Image.new("RGB", (1000, 800), (128, 128, 128))
    return root, db, eng, image_for


def run_all(root, db, eng, image_for):
    return faces.run_faces(db, root, eng, image_for=image_for)


def face_of(db, fn):
    return db.conn().execute("SELECT f.* FROM faces f JOIN items i ON i.id=f.item_id WHERE i.rel LIKE ?",
                             ("%/" + fn,)).fetchone()


def test_pipeline_fake_exemplar_match_cluster(fake_setup):
    root, db, eng, image_for = fake_setup
    r = run_all(root, db, eng, image_for)
    assert r["detect"]["done"] == 10 and r["detect"]["faces"] == 10
    assert r["exemplars"]["created"] == 2
    assert face_of(db, "A_0.jpg")["state"] == "confirmed" and face_of(db, "A_0.jpg")["source"] == "xmp"
    for k in range(1, 4):
        f = face_of(db, f"A_{k}.jpg")
        assert f["state"] == "suggested"
    assert face_of(db, "B_2.jpg")["state"] == "suggested"
    # C 3장 = 묶음 1개
    assert r["cluster"]["clusters"] == 1 and r["cluster"]["clustered"] == 3
    s = faces.people_summary(db)
    assert {p["name"] for p in s["persons"]} == {"에이", "비"}
    assert len(s["suggestions"]) == 5 and s["clusters"][0]["size"] == 3
    d = [f["dist"] for f in s["clusters"][0]["faces"]]
    assert d == sorted(d, reverse=True)                       # 중심에서 먼 순
    assert s["accuracy_note"] == "제안 정확도: 아직 검증 안 됨" and s["rotated_excluded"] == 0
    # 재실행해도 단계 끝난 항목은 다시 검출 안 함
    assert faces.detect_faces(db, root, None, eng, image_for=image_for)["done"] == 0


def test_reject_is_not_resuggested(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    f = face_of(db, "A_1.jpg")
    pid = f["person_id"]
    faces.reject(db, [f["id"]], pid)
    assert face_of(db, "A_1.jpg")["state"] == "unknown"
    faces.match_faces(db)
    assert face_of(db, "A_1.jpg")["state"] == "unknown"
    assert face_of(db, "A_2.jpg")["state"] == "suggested"


def test_rerun_keeps_confirmed_and_removed(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    c_faces = [face_of(db, f"C_{k}.jpg")["id"] for k in range(3)]
    pid = faces.create_person(db, "씨")["id"]
    faces.assign(db, c_faces[:2], pid)
    faces.remove_from_cluster(db, [c_faces[2]])
    faces.match_faces(db)
    faces.cluster_faces(db)
    assert face_of(db, "C_0.jpg")["state"] == "confirmed"
    assert face_of(db, "C_2.jpg")["state"] == "rejected" and face_of(db, "C_2.jpg")["cluster"] is None
    assert faces.people_summary(db)["unknown_count"] == 1


def test_assign_limit_60(fake_setup):
    root, db, eng, image_for = fake_setup
    pid = faces.create_person(db, "x")["id"]
    with pytest.raises(ValueError):
        faces.assign(db, list(range(1, 62)), pid)
    assert faces.assign(db, [], pid) == {"assigned": 0}


def test_create_person_nfc_exact(db):
    nfd = unicodedata.normalize("NFD", "  홍길동 ")
    a = faces.create_person(db, nfd)
    assert a["created"] and a["name"] == unicodedata.normalize("NFC", "홍길동")
    b = faces.create_person(db, "홍길동")
    assert b == {"id": a["id"], "name": a["name"], "created": False}
    assert faces.create_person(db, "홍길동2")["id"] != a["id"]
    with pytest.raises(ValueError):
        faces.create_person(db, "  ")


def test_rotated_photo_not_exemplar(fake_setup):
    root, db, eng, image_for = fake_setup
    db.conn().execute("UPDATE items SET orientation=6 WHERE rel LIKE '%/A_0.jpg'")
    r = run_all(root, db, eng, image_for)
    assert r["exemplars"]["rotated_excluded"] == 1 and r["exemplars"]["created"] == 1
    assert face_of(db, "A_0.jpg")["state"] != "confirmed"
    assert faces.people_summary(db)["rotated_excluded"] == 1
    # 이름 목록(모델 없이 보이는 xmp 이름)에는 여전히 나옴
    assert "에이" in {p["name"] for p in faces.people_summary(db)["persons"]}


def _confirm_suggestions(db):
    s = faces.people_summary(db)
    by = {}
    for g in s["suggestions"]:
        by.setdefault(g["person_id"], []).append(g["face_id"])
    for pid, ids in by.items():
        faces.assign(db, ids, pid)
    return s


def test_xmp_preview_excludes_moved_and_gone(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    _confirm_suggestions(db)
    c = db.conn()
    p = faces.xmp_preview(db)
    assert p["photos"] == 5 and p["suggest_confirmed"] == 5 and p["cluster_named"] == 0
    a1 = face_of(db, "A_1.jpg")["item_id"]
    a2 = face_of(db, "A_2.jpg")["item_id"]
    c.execute("INSERT INTO moves(batch,item_id,src,dst,state,at) VALUES('m1',?,'s','d','done',0)", (a1,))
    c.execute("UPDATE items SET gone=1 WHERE id=?", (a2,))
    p = faces.xmp_preview(db)
    assert p["photos"] == 3
    names = {x["name"]: x["photos"] for x in p["persons"]}
    assert names == {"에이": 1, "비": 2}
    w = faces.xmp_write_batch(db, root)
    assert w["written"] == 3
    assert not (root / "2025" / "A_1.jpg.xmp").exists() and not (root / "2025" / "A_2.jpg.xmp").exists()


def test_xmp_write_and_undo_roundtrip(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    _confirm_suggestions(db)
    c_ids = [face_of(db, f"C_{k}.jpg")["id"] for k in range(3)]
    pid = faces.create_person(db, "씨")["id"]
    faces.assign(db, c_ids, pid)
    p = faces.xmp_preview(db)
    assert p["suggest_confirmed"] == 5 and p["cluster_named"] == 3 and p["photos"] == 8
    a0 = (root / "2025" / "A_0.jpg.xmp").read_text("utf-8")
    w = faces.xmp_write_batch(db, root)
    assert w["written"] == 8 and w["created"] == 8 and not w["conflicts"] and not w["errors"]
    info = xmp.read_xmp(root / "2025" / "C_1.jpg.xmp")
    assert info.persons == ["씨"] and len(info.regions) == 1
    assert abs(info.regions[0].x - 0.45) < 1e-4 and abs(info.regions[0].w - 0.3) < 1e-4
    assert (root / "2025" / "A_0.jpg.xmp").read_text("utf-8") == a0   # 견본(이미 xmp) 사진은 안 씀
    c = db.conn()
    assert c.execute("SELECT state FROM xmp_batches WHERE batch=?", (w["batch"],)).fetchone()[0] == "done"
    assert c.execute("SELECT COUNT(*) FROM xmp_writes WHERE batch=?", (w["batch"],)).fetchone()[0] == 8
    rec = json.loads(c.execute("SELECT added FROM xmp_writes WHERE batch=? LIMIT 1", (w["batch"],)).fetchone()[0])
    assert rec["created"] is True and rec["added_values"]
    assert faces.xmp_preview(db)["photos"] == 0               # 이미 쓴 건 다시 안 씀
    u = faces.xmp_undo_batch(db, root, w["batch"])
    assert u["undone"] == 8 and not u["failed"]
    assert not (root / "2025" / "C_1.jpg.xmp").exists()
    trash = root / "_organizer" / "xmp-backup" / w["batch"] / "undone"
    assert (trash / "2025" / "C_1.jpg.xmp").exists()          # 삭제가 아니라 이동(루트 기준 상대경로, F12)
    assert faces.xmp_preview(db)["photos"] == 8               # 되돌리면 다시 기록 대상


def test_xmp_write_existing_sidecar_backup_and_conflict(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    # B_1 에 다른 이름 영역이 같은 자리에 있는 사이드카를 만들어 둔다 → 충돌
    (root / "2025" / "B_1.jpg.xmp").write_text(xmp_with_regions([("다른사람", [0.3, 0.2, 0.6, 0.6])]), "utf-8")
    f = face_of(db, "B_1.jpg")
    db.conn().execute("UPDATE items SET has_xmp=1 WHERE id=?", (f["item_id"],))
    db.conn().execute("INSERT OR IGNORE INTO companions(item_id, rel, rel_nfc, role) VALUES(?,?,?,'xmp')",
                      (f["item_id"], "2025/B_1.jpg.xmp", "2025/B_1.jpg.xmp"))
    pid = db.conn().execute("SELECT id FROM persons WHERE name='비'").fetchone()[0]
    faces.assign(db, [f["id"]], pid)
    w = faces.xmp_write_batch(db, root)
    assert any(cf["name"] == "비" and cf["existing_name"] == "다른사람" for cf in w["conflicts"])
    assert "비" not in xmp.read_xmp(root / "2025" / "B_1.jpg.xmp").persons
    assert faces.xmp_preview(db)["photos"] == 1               # 충돌은 기록 안 된 채 남음


def test_face_crop_bytes(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    fid = face_of(db, "A_1.jpg")["id"]
    b = faces.face_crop(db, root, fid, image_for=image_for)
    im = Image.open(__import__("io").BytesIO(b))
    assert im.format == "JPEG" and max(im.size) <= config.FACE_CROP_EDGE
    with pytest.raises(KeyError):
        faces.face_crop(db, root, 99999, image_for=image_for)


def test_detect_marks_gone(root, db):
    make_image(root / "2025" / "a.jpg", 1)
    scan_into_db(db, str(root))
    (root / "2025" / "a.jpg").unlink()
    r = faces.detect_faces(db, root, None, FakeEngine({}))
    assert r["gone"] == 1
    assert db.conn().execute("SELECT gone FROM items").fetchone()[0] == 1


def test_detect_gone_rule_matches_scan(root, db):
    """사라진 사진: 이동 도중(intent)이면 gone 아님, 이동을 마친(done) 건 gone=1(F5 — scan 과 같은 규칙)."""
    make_image(root / "2025" / "a.jpg", 1)
    make_image(root / "2025" / "b.jpg", 2)
    scan_into_db(db, str(root))
    ids = {r["rel"]: r["id"] for r in db.conn().execute("SELECT id, rel FROM items")}
    a, b = ids["2025/a.jpg"], ids["2025/b.jpg"]
    (root / "2025" / "a.jpg").unlink()
    (root / "2025" / "b.jpg").unlink()
    with db.transaction() as tx:
        tx.execute("INSERT INTO moves(batch,item_id,src,dst,state,at) VALUES('m',?,'2025/a.jpg','_삭제예정/a.jpg','intent',0)", (a,))
        tx.execute("INSERT INTO moves(batch,item_id,src,dst,state,at) VALUES('m',?,'2025/b.jpg','_삭제예정/b.jpg','done',0)", (b,))
    r = faces.detect_faces(db, root, None, FakeEngine({}))
    gone = {x["id"]: x["gone"] for x in db.conn().execute("SELECT id, gone FROM items")}
    assert r["gone"] == 1 and gone[a] == 0 and gone[b] == 1


# ====================================================================== 공개 샘플 + 실제 모델


@pytest.fixture(scope="module")
def engine():
    if not HAVE_MODEL:
        pytest.skip("모델 사본 없음")
    return faces.FaceEngine(models_root=MODELS)


def _copy_samples(root: Path) -> dict[str, str]:
    """root/2025/<person>__<file> 로 복사. 반환 {파일명: 인물}."""
    out = {}
    for p in sorted(SAMPLES.glob("*/*.jpg")):
        dst = root / "2025" / f"{p.parent.name}__{p.name}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
        out[dst.name] = p.parent.name
    return out


@needs_model
def test_public_samples_exemplar_and_matching(root, db, engine):
    truth = _copy_samples(root)
    assert len(truth) == 8
    # 인물마다 첫 장 하나를 osxphotos 식 xmp 견본으로: 박스는 같은 썸네일 파이프라인으로 검출한 자리에서 조금 비켜 씀
    from phototidy.thumbs import decode_thumb
    seeds = {}
    for fn, who in truth.items():
        if who not in seeds:
            seeds[who] = fn
    for who, fn in seeds.items():
        im = decode_thumb(str(root / "2025" / fn))
        (x0, y0, x1, y1), det, _ = max(engine.detect(im), key=lambda f: (f[0][2] - f[0][0]) * (f[0][3] - f[0][1]))
        W, H = im.size
        dx = (x1 - x0) * 0.05
        box = [(x0 + dx) / W, (y0 - dx) / H, (x1 + dx) / W, (y1 + dx) / H]
        (root / "2025" / (fn + ".xmp")).write_text(xmp_with_regions([(who, box)]), "utf-8")
    scan_into_db(db, str(root))
    r = faces.run_faces(db, root, engine)
    print("\nrun_faces:", r)
    assert r["detect"]["done"] == 8 and r["detect"]["faces"] >= 8
    assert r["exemplars"]["created"] == 3 and r["exemplars"]["unmatched"] == 0
    c = db.conn()
    ok = total = 0
    for row in c.execute("SELECT f.state, p.name, i.rel FROM faces f JOIN items i ON i.id=f.item_id "
                         "LEFT JOIN persons p ON p.id=f.person_id"):
        fn = Path(row["rel"]).name
        if fn in seeds.values():
            continue
        total += 1
        ok += row["state"] == "suggested" and row["name"] == truth[fn]
    print(f"제안 정답 {ok}/{total}")
    assert total == 5 and ok == 5


@needs_model
def test_public_samples_dbscan(root, db, engine):
    truth = _copy_samples(root)
    scan_into_db(db, str(root))
    r = faces.run_faces(db, root, engine)
    print("\ncluster:", r["cluster"])
    c = db.conn()
    by_cluster: dict = {}
    for row in c.execute("SELECT f.cluster, i.rel FROM faces f JOIN items i ON i.id=f.item_id"):
        by_cluster.setdefault(row["cluster"], set()).add(truth[Path(row["rel"]).name])
    # biden 3장·obama 3장 = 묶음 2개(각각 한 사람), harris 2장 = min_samples 3 미만이라 노이즈
    clusters = {k: v for k, v in by_cluster.items() if k is not None}
    assert sorted(len(v) for v in clusters.values()) == [1, 1]
    assert {next(iter(v)) for v in clusters.values()} == {"biden", "obama"}
    assert by_cluster.get(None) == {"harris"}
    s = faces.people_summary(db)
    assert s["unknown_count"] == 2 and len(s["clusters"]) == 2
    crop = faces.face_crop(db, root, s["clusters"][0]["faces"][0]["face_id"])
    assert crop[:2] == b"\xff\xd8"


# ---------------------------------------------------------------- F4 리뷰 후속


def test_redetect_carries_rejected_and_face_rejects(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    c2 = face_of(db, "C_2.jpg")
    a1 = face_of(db, "A_1.jpg")
    faces.remove_from_cluster(db, [c2["id"]])
    faces.reject(db, [a1["id"]], a1["person_id"])
    # 박스가 조금 움직여(IoU ≥ 0.5) 다시 검출되게: 단계 기록을 지우고 재실행
    eng.table["C_2.jpg"] = [([0.31, 0.21, 0.61, 0.61], 0.9, eng.table["C_2.jpg"][0][2])]
    with db.transaction() as tx:
        tx.execute("DELETE FROM steps WHERE step=?", (config.STEP_FACES,))
    faces.detect_faces(db, root, None, eng, image_for=image_for)
    n2, na = face_of(db, "C_2.jpg"), face_of(db, "A_1.jpg")
    assert n2["id"] != c2["id"] and n2["state"] == "rejected"
    assert na["id"] != a1["id"]
    rj = {r[0] for r in db.conn().execute("SELECT person_id FROM face_rejects WHERE face_id=?", (na["id"],))}
    assert rj == {a1["person_id"]}
    faces.match_faces(db)
    faces.cluster_faces(db)
    assert face_of(db, "A_1.jpg")["state"] == "unknown"                   # 다시 제안되지 않음
    assert face_of(db, "C_2.jpg")["state"] == "rejected"                   # 다시 묶이지 않음
    # 자리가 다르면(IoU < 0.5) 이월 안 함
    eng.table["C_2.jpg"] = [([0.0, 0.0, 0.2, 0.2], 0.9, eng.table["C_2.jpg"][0][2])]
    with db.transaction() as tx:
        tx.execute("DELETE FROM steps WHERE step=?", (config.STEP_FACES,))
    faces.detect_faces(db, root, None, eng, image_for=image_for)
    assert face_of(db, "C_2.jpg")["state"] == "unknown"


def test_xmp_undo_twice_is_noop(fake_setup):
    root, db, eng, image_for = fake_setup
    run_all(root, db, eng, image_for)
    _confirm_suggestions(db)
    w = faces.xmp_write_batch(db, root)
    assert faces.xmp_undo_batch(db, root, w["batch"])["undone"] == w["written"]
    u2 = faces.xmp_undo_batch(db, root, w["batch"])
    assert u2 == {"batch": w["batch"], "undone": 0, "failed": [], "noop": True}
    assert db.conn().execute("SELECT state FROM xmp_batches WHERE batch=?", (w["batch"],)).fetchone()[0] == "undone"
