"""phototidy/xmp.py 테스트 — 합성 osxphotos 형식 사이드카만 사용(개인 데이터 없음)."""
import json
import os
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from phototidy import xmp  # noqa: E402
from phototidy.xmp import Region  # noqa: E402

XP_B = '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>'
XP_E = '<?xpacket end="w"?>'


def sample(names=("김철수",), amp_name=None, rating=5):
    """osxphotos xmp_sidecar.mako 모양(네임스페이스별 Description). amp_name 은 이스케이프 안 된 이름."""
    persons = "".join("<rdf:li>%s</rdf:li>" % n for n in names)
    lis = ""
    for n, x in zip(list(names) + ([amp_name] if amp_name else []), (0.25, 0.75, 0.5)):
        lis += (
            '<rdf:li rdf:parseType="Resource"><mwg-rs:Area rdf:parseType="Resource">'
            "<stArea:h>0.100000</stArea:h><stArea:w>0.100000</stArea:w>"
            "<stArea:x>%f</stArea:x><stArea:y>0.300000</stArea:y><stArea:unit>normalized</stArea:unit>"
            "</mwg-rs:Area><mwg-rs:Name>%s</mwg-rs:Name><mwg-rs:Rotation>0.0</mwg-rs:Rotation>"
            "<mwg-rs:Type>Face</mwg-rs:Type></rdf:li>" % (x, n)
        )
    return f"""{XP_B}
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 5.4.0">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
 <dc:subject><rdf:Bag><rdf:li>자동/장면/음식</rdf:li><rdf:li>여행</rdf:li></rdf:Bag></dc:subject>
</rdf:Description>
<rdf:Description rdf:about="" xmlns:digiKam="http://www.digikam.org/ns/1.0/">
 <digiKam:TagsList><rdf:Seq><rdf:li>자동/장면/음식</rdf:li></rdf:Seq></digiKam:TagsList>
</rdf:Description>
<rdf:Description rdf:about="" xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/">
 <Iptc4xmpExt:PersonInImage><rdf:Bag>{persons}</rdf:Bag></Iptc4xmpExt:PersonInImage>
</rdf:Description>
<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/">
 <xmp:Rating>{rating}</xmp:Rating>
</rdf:Description>
<rdf:Description rdf:about="" xmlns:exif="http://ns.adobe.com/exif/1.0/">
 <exif:GPSLatitude>37,33.99N</exif:GPSLatitude><exif:GPSLongitude>126,58.5E</exif:GPSLongitude>
</rdf:Description>
<rdf:Description rdf:about="" xmlns:mwg-rs="http://www.metadataworkinggroup.com/schemas/regions/"
  xmlns:stArea="http://ns.adobe.com/xmp/sType/Area#" xmlns:stDim="http://ns.adobe.com/xap/1.0/sType/Dimensions#">
 <mwg-rs:Regions rdf:parseType="Resource">
  <mwg-rs:AppliedToDimensions rdf:parseType="Resource"><stDim:h>3000</stDim:h><stDim:w>4000</stDim:w><stDim:unit>pixel</stDim:unit></mwg-rs:AppliedToDimensions>
  <mwg-rs:RegionList><rdf:Bag>{lis}</rdf:Bag></mwg-rs:RegionList>
 </mwg-rs:Regions>
</rdf:Description>
</rdf:RDF>
</x:xmpmeta>
{XP_E}
"""


@pytest.fixture
def d(tmp_path):
    return tmp_path


def photo(d, name="IMG_0001.HEIC"):
    p = d / name
    p.write_bytes(b"not a real image")
    return p


def put(d, name, text):
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------- 읽기


def test_read_osxphotos_sample(d):
    p = put(d, "a.xmp", sample())
    info = xmp.read_xmp(p)
    assert info.ok and info.error is None
    assert info.persons == ["김철수"]
    assert len(info.regions) == 1
    r = info.regions[0]
    assert (r.name, r.x, r.y, r.w, r.h, r.type) == ("김철수", 0.25, 0.3, 0.1, 0.1, "Face")
    assert info.keywords == ["자동/장면/음식", "여행"]  # dc:subject + digiKam:TagsList 합침(중복 제거)
    assert info.rating == 5
    assert info.gps == pytest.approx((37.5665, 126.975))


def test_read_missing_returns_none(d):
    assert xmp.read_xmp(d / "nope.xmp") is None


def test_read_unescaped_ampersand_name(d):
    p = put(d, "a.xmp", sample(names=("김철수",), amp_name="A&B 상회"))
    info = xmp.read_xmp(p)
    assert info.ok, info.error
    assert [r.name for r in info.regions] == ["김철수", "A&B 상회"]


def test_read_parse_failure(d):
    p = put(d, "a.xmp", "<x:xmpmeta><broken")
    info = xmp.read_xmp(p)
    assert info is not None and info.ok is False and info.error
    p2 = put(d, "b.xmp", "")
    assert xmp.read_xmp(p2).ok is False


def test_read_nfd_names_become_nfc(d):
    nfd = unicodedata.normalize("NFD", "김철수")
    p = put(d, "a.xmp", sample(names=(nfd,)))
    info = xmp.read_xmp(p)
    assert info.persons == ["김철수"] and info.regions[0].name == "김철수"


# ---------------------------------------------------------------- 경로


def test_new_sidecar_path(d):
    assert xmp.new_sidecar_path(d / "IMG_0001.HEIC").name == "IMG_0001.HEIC.xmp"
    assert xmp.new_sidecar_path(d / "a.jpg").name == "a.jpg.xmp"


def test_sidecar_paths_case_and_nfc(d):
    ph = photo(d, unicodedata.normalize("NFC", "여행.jpg"))
    put(d, unicodedata.normalize("NFD", "여행.JPG.XMP"), sample())  # NFD + 대문자
    put(d, "여행.xmp", sample())
    put(d, "._여행.jpg.xmp", "junk")  # 앱 쓰레기 무시
    names = [p.name for p in xmp.sidecar_paths(ph)]
    assert len(names) == 2
    assert unicodedata.normalize("NFC", names[0]).casefold() == "여행.jpg.xmp"
    assert names[1] == "여행.xmp"
    assert xmp.sidecar_paths(d / "none.jpg") == []


# ---------------------------------------------------------------- 새 사이드카


def test_create_new_sidecar_and_undo_moves_to_trash(d):
    ph = photo(d)
    plan = xmp.plan_write(ph, ["이영희"], [Region("이영희", 0.5, 0.5, 0.2, 0.2)], 1, dims=(4000, 3000))
    assert plan.target.name == "IMG_0001.HEIC.xmp" and not plan.target_exists
    res = xmp.apply_write(plan, d / "backup")
    assert res.ok and res.created and res.path == d / "IMG_0001.HEIC.xmp"
    assert res.backup_path is None
    json.dumps(res.to_dict())  # 직렬화 가능
    assert [a["kind"] for a in res.added_values] == ["person", "region"]
    text = res.path.read_text(encoding="utf-8")
    assert text.startswith(XP_B) and text.rstrip().endswith(XP_E)
    info = xmp.read_xmp(res.path)
    assert info.persons == ["이영희"] and info.regions[0].name == "이영희"
    assert not list(d.glob("._tmp-*"))

    trash = d / "trash"
    u = xmp.undo_write(json.loads(json.dumps(res.to_dict())), trash)
    assert u.ok and u.action == "moved_to_trash"
    assert not res.path.exists()
    assert u.trashed_to.parent == trash and u.trashed_to.exists()  # 삭제가 아니라 이동


def test_created_then_second_write_then_undo_first_keeps_second(d):
    ph = photo(d)
    r1 = xmp.apply_write(xmp.plan_write(ph, ["가"], [], 1), d / "bk")
    assert r1.created
    r2 = xmp.apply_write(xmp.plan_write(ph, ["나"], [Region("나", 0.7, 0.7, 0.1, 0.1)], 1), d / "bk")
    assert r2.ok and not r2.created
    u = xmp.undo_write(r1.to_dict(), d / "trash")  # created 이지만 뒤에 "나" 가 얹혔으니 파일째 옮기면 안 됨
    assert u.ok and u.action == "removed_values"
    info = xmp.read_xmp(r1.path)
    assert info.persons == ["나"] and [r.name for r in info.regions] == ["나"]
    assert not (d / "trash").exists() or not list((d / "trash").iterdir())


# ---------------------------------------------------------------- 기존 사이드카


def test_merge_preserves_everything_and_backs_up(d):
    ph = photo(d)
    sc = put(d, "IMG_0001.HEIC.xmp", sample(amp_name="A&B 상회"))
    orig = sc.read_bytes()
    plan = xmp.plan_write(ph, ["이영희", "김철수"], [Region("이영희", 0.5, 0.7, 0.1, 0.1)], 1)
    assert plan.add_persons == ["이영희"]  # 김철수는 이미 있음
    res = xmp.apply_write(plan, d / "bk")
    assert res.ok and not res.created
    assert res.backup_path.read_bytes() == orig  # 원본 그대로 백업
    info = xmp.read_xmp(sc)
    assert info.persons == ["김철수", "이영희"]
    assert [r.name for r in info.regions] == ["김철수", "A&B 상회", "이영희"]
    assert info.rating == 5 and info.gps is not None
    assert info.keywords == ["자동/장면/음식", "여행"]
    text = sc.read_text(encoding="utf-8")
    assert text.startswith(XP_B) and text.rstrip().endswith(XP_E)
    assert "A&amp;B 상회" in text  # 깨진 XML 이 올바르게 이스케이프됨
    assert 'xmlns:mwg-rs="http://www.metadataworkinggroup.com/schemas/regions/"' in text
    assert "ns0:" not in text and "ns1:" not in text  # 접두 보존


def test_backup_name_collision_gets_suffix(d):
    ph = photo(d)
    put(d, "IMG_0001.HEIC.xmp", sample())
    b1 = xmp.apply_write(xmp.plan_write(ph, ["가"], [], 1), d / "bk").backup_path
    b2 = xmp.apply_write(xmp.plan_write(ph, ["나"], [], 1), d / "bk").backup_path
    assert b1 != b2 and b1.exists() and b2.exists()
    assert b1.name == "IMG_0001.HEIC.xmp" and b2.name == "IMG_0001.HEIC-2.xmp"


def test_idempotent_second_plan_is_empty(d):
    ph = photo(d)
    put(d, "IMG_0001.HEIC.xmp", sample())
    reg = Region("이영희", 0.5, 0.7, 0.1, 0.1)
    assert xmp.apply_write(xmp.plan_write(ph, ["이영희"], [reg], 1), d / "bk").added_values
    p2 = xmp.plan_write(ph, ["이영희"], [reg], 1)
    assert p2.nothing_to_write
    r = xmp.apply_write(p2, d / "bk")
    assert r.ok and r.added_values == [] and r.backup_path is None


def test_undo_removes_only_added_values_and_second_write_survives(d):
    ph = photo(d)
    sc = put(d, "IMG_0001.HEIC.xmp", sample())
    before = xmp.read_xmp(sc)
    r1 = xmp.apply_write(xmp.plan_write(ph, ["가"], [Region("가", 0.6, 0.6, 0.1, 0.1)], 1), d / "bk")
    r2 = xmp.apply_write(xmp.plan_write(ph, ["나"], [Region("나", 0.8, 0.8, 0.1, 0.1)], 1), d / "bk")
    assert r1.ok and r2.ok
    u1 = xmp.undo_write(r1.to_dict(), d / "trash")
    assert u1.ok and u1.action == "removed_values"
    info = xmp.read_xmp(sc)
    assert info.persons == ["김철수", "나"]
    assert [r.name for r in info.regions] == ["김철수", "나"]
    assert sc.exists()
    u2 = xmp.undo_write(r2.to_dict(), d / "trash")
    assert u2.ok
    after = xmp.read_xmp(sc)
    assert after.persons == before.persons and after.regions == before.regions
    assert after.keywords == before.keywords and after.rating == before.rating and after.gps == before.gps
    # 두 번째 되돌리기를 또 해도 안전
    assert xmp.undo_write(r2.to_dict(), d / "trash").action == "noop"
    # 새 값이 없던 컨테이너(없던 Description)는 정리됨 — 다시 읽어도 깨끗
    assert xmp.read_xmp(sc).ok


def test_undo_keeps_preexisting_same_name_person_in_other_form(d):
    """되돌리기는 기록한 값만 지운다 — 기존 사이드카에 원래 있던 다른 인물은 그대로."""
    ph = photo(d)
    sc = put(d, "IMG_0001.HEIC.xmp", sample(names=("김철수", "박민수")))
    r = xmp.apply_write(xmp.plan_write(ph, ["이영희"], [], 1), d / "bk")
    xmp.undo_write(r.to_dict(), d / "trash")
    assert xmp.read_xmp(sc).persons == ["김철수", "박민수"]


def test_stem_sidecar_used_when_no_filename_sidecar(d):
    ph = photo(d)
    sc = put(d, "IMG_0001.xmp", sample())
    plan = xmp.plan_write(ph, ["이영희"], [], 1)
    assert plan.target == sc and plan.target_exists
    assert xmp.apply_write(plan, d / "bk").ok
    assert "이영희" in xmp.read_xmp(sc).persons
    assert not (d / "IMG_0001.HEIC.xmp").exists()


# ---------------------------------------------------------------- 방향 · 충돌 · 이름 없는 Region


def test_orientation_6_writes_no_regions(d):
    ph = photo(d)
    plan = xmp.plan_write(ph, ["이영희"], [Region("이영희", 0.5, 0.5, 0.2, 0.2)], 6)
    assert plan.add_regions == [] and plan.regions_ignored and plan.add_persons == ["이영희"]
    res = xmp.apply_write(plan, d / "bk")
    info = xmp.read_xmp(res.path)
    assert info.persons == ["이영희"] and info.regions == []
    assert "Regions" not in res.path.read_text(encoding="utf-8")


def test_conflict_when_different_name_same_area(d):
    ph = photo(d)
    sc = put(d, "IMG_0001.HEIC.xmp", sample())  # 김철수 @ x=.25 y=.3 w=h=.1
    plan = xmp.plan_write(
        ph, ["이영희", "박민수"],
        [Region("이영희", 0.26, 0.31, 0.1, 0.1),   # 거의 같은 영역 → 충돌
         Region("박민수", 0.6, 0.6, 0.1, 0.1)], 1)
    assert [c["name"] for c in plan.conflicts] == ["이영희"]
    assert plan.conflicts[0]["existing_name"] == "김철수" and plan.conflicts[0]["iou"] >= 0.3
    assert [r.name for r in plan.add_regions] == ["박민수"]
    assert plan.add_persons == ["박민수"]  # 충돌 난 이름의 PersonInImage 도 같이 뺌
    res = xmp.apply_write(plan, d / "bk")
    assert [c["name"] for c in res.conflicts] == ["이영희"]
    assert "이영희" not in xmp.read_xmp(sc).persons


def test_same_name_same_area_is_not_conflict_just_skipped(d):
    ph = photo(d)
    put(d, "IMG_0001.HEIC.xmp", sample())
    plan = xmp.plan_write(ph, [], [Region("김철수", 0.26, 0.31, 0.1, 0.1)], 1)
    assert plan.conflicts == [] and plan.add_regions == []


def test_unnamed_existing_region_untouched_and_no_conflict(d):
    ph = photo(d)
    text = sample().replace("<mwg-rs:Name>김철수</mwg-rs:Name>", "")
    sc = put(d, "IMG_0001.HEIC.xmp", text)
    assert xmp.read_xmp(sc).regions[0].name == ""
    plan = xmp.plan_write(ph, ["이영희"], [Region("이영희", 0.25, 0.3, 0.1, 0.1)], 1)
    assert plan.conflicts == [] and len(plan.add_regions) == 1
    res = xmp.apply_write(plan, d / "bk")
    assert res.ok
    regs = xmp.read_xmp(sc).regions
    assert [r.name for r in regs] == ["", "이영희"] and regs[0].x == 0.25
    xmp.undo_write(res.to_dict(), d / "trash")
    regs = xmp.read_xmp(sc).regions
    assert [r.name for r in regs] == [""]


# ---------------------------------------------------------------- 파싱 실패 = 보호


def test_unparseable_sidecar_is_never_written(d):
    ph = photo(d)
    sc = put(d, "IMG_0001.HEIC.xmp", "<x:xmpmeta><rdf:RDF><oops")
    orig = sc.read_bytes()
    plan = xmp.plan_write(ph, ["이영희"], [], 1)
    assert plan.error
    res = xmp.apply_write(plan, d / "bk")
    assert res.ok is False and res.error
    assert sc.read_bytes() == orig
    assert not (d / "bk").exists()


def test_failed_verification_leaves_original(d, monkeypatch):
    ph = photo(d)
    sc = put(d, "IMG_0001.HEIC.xmp", sample())
    orig = sc.read_bytes()
    calls = {"n": 0}

    def fake_fp(root):
        # 첫 호출(쓰기 전)엔 가짜 값을 끼우고 이후(쓰기 후)엔 비운다 -> 보존 검증이 실패해야 함
        calls["n"] += 1
        return {("/가짜", "값")} if calls["n"] == 1 else set()

    monkeypatch.setattr(xmp, "_fingerprint", fake_fp)
    res = xmp.apply_write(xmp.plan_write(ph, ["이영희"], [], 1), d / "bk")
    assert res.ok is False and "보존 검증" in res.error
    assert sc.read_bytes() == orig
    assert not list(d.glob("._tmp-*"))


# ---------------------------------------------------------------- exiftool 상호 확인


@pytest.mark.skipif(not Path("/opt/homebrew/bin/exiftool").exists(), reason="exiftool 없음")
def test_exiftool_sees_written_values(d):
    ph = photo(d)
    put(d, "IMG_0001.HEIC.xmp", sample())
    res = xmp.apply_write(xmp.plan_write(ph, ["이영희"], [Region("이영희", 0.5, 0.7, 0.1, 0.1)], 1), d / "bk")
    assert res.ok
    out = subprocess.run(["/opt/homebrew/bin/exiftool", "-j", "-struct", "-a", "-G1", str(res.path)],
                         capture_output=True, text=True, check=True).stdout
    data = json.loads(out)[0]
    blob = json.dumps(data, ensure_ascii=False)
    assert "이영희" in blob and "김철수" in blob
    assert "XMP-iptcExt:PersonInImage" in data and "이영희" in data["XMP-iptcExt:PersonInImage"]
    assert "XMP-mwg-rs:RegionInfo" in data
    names = [r.get("Name") for r in data["XMP-mwg-rs:RegionInfo"]["RegionList"]]
    assert "이영희" in names and "김철수" in names


# ---------------------------------------------------------------- 리뷰 지적 수정


def test_undo_with_description_without_about_attr(d):
    ph = photo(d)
    src = (XP_B + '\n<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
           '<rdf:Description xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="5"/></rdf:RDF></x:xmpmeta>\n' + XP_E + "\n")
    put(d, "IMG_0001.HEIC.xmp", src)
    res = xmp.apply_write(xmp.plan_write(ph, ["가나"], [], 1), d / "bk")
    assert res.ok, res.error
    u = xmp.undo_write(json.loads(json.dumps(res.to_dict())), d / "trash")
    assert u.ok and u.action == "removed_values", u.error
    info = xmp.read_xmp(d / "IMG_0001.HEIC.xmp")
    assert info.rating == 5 and info.persons == []


def test_comments_in_sidecar_are_protected(d):
    ph = photo(d)
    text = sample().replace("<rdf:RDF", "<!-- 소중한 메모 -->\n<rdf:RDF", 1)
    p = put(d, "IMG_0001.HEIC.xmp", text)
    before = p.read_text(encoding="utf-8")
    res = xmp.apply_write(xmp.plan_write(ph, ["새사람"], [], 1), d / "bk")
    assert not res.ok and res.error == "comments"
    assert p.read_text(encoding="utf-8") == before


def test_create_new_sidecar_does_not_overwrite_racing_file(d, monkeypatch):
    ph = photo(d)
    plan = xmp.plan_write(ph, ["가"], [], 1)
    target = plan.target
    real = xmp._write_atomic

    def racing(t, text, verify, mode, exclusive=False):
        target.write_text("누군가 먼저 만듦", encoding="utf-8")      # 검증 직전에 경쟁 생성
        return real(t, text, verify, mode, exclusive)
    monkeypatch.setattr(xmp, "_write_atomic", racing)
    res = xmp.apply_write(plan, d / "bk")
    assert not res.ok
    assert target.read_text(encoding="utf-8") == "누군가 먼저 만듦"
    assert not list(d.glob("._tmp-*"))


# ---------------------------------------------------------------- F4 리뷰 후속


def _ok(_p):
    return None


def test_exclusive_link_ok_but_tmp_unlink_fails_is_success(tmp_path, monkeypatch):
    target = tmp_path / "a.jpg.xmp"
    real_unlink = os.unlink
    calls = []

    def bad_unlink(p, *a, **k):
        if "._tmp-" in str(p) and not calls:
            calls.append(p)
            raise PermissionError("tmp 지우기 실패(가짜)")
        return real_unlink(p, *a, **k)
    monkeypatch.setattr(xmp.os, "unlink", bad_unlink)
    xmp._write_atomic(target, "<x/>", _ok, None, exclusive=True)        # 예외 없이 성공
    assert target.read_text("utf-8") == "<x/>" and calls


def test_exclusive_fallback_replace_failure_cleans_placeholder(tmp_path, monkeypatch):
    target = tmp_path / "b.jpg.xmp"

    def no_link(*a, **k):
        raise OSError(45, "하드링크 안 됨(가짜)")

    def bad_replace(*a, **k):
        raise OSError(5, "replace 실패(가짜)")
    monkeypatch.setattr(xmp.os, "link", no_link)
    monkeypatch.setattr(xmp.os, "replace", bad_replace)
    with pytest.raises(OSError):
        xmp._write_atomic(target, "<x/>", _ok, None, exclusive=True)
    assert not target.exists()                                           # 빈 자리 파일 없음
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("._tmp-")]
