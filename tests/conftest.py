"""합성 "사진" 트리 픽스처 — 개인 사진은 쓰지 않는다 (PIL 합성 + 빈 바이트 파일)."""
from __future__ import annotations

import os
import random
import sys
import unicodedata
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

XMP_OSXPHOTOS = """<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 5.4.0">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:digiKam="http://www.digikam.org/ns/1.0/"
     xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/"
     xmlns:xmp="http://ns.adobe.com/xap/1.0/"
     xmlns:mwg-rs="http://www.metadataworkinggroup.com/schemas/regions/"
     xmlns:stArea="http://ns.adobe.com/xmp/sType/Area#"
     xmlns:stDim="http://ns.adobe.com/xap/1.0/sType/Dimensions#">
   <dc:subject><rdf:Bag><rdf:li>자동/풍경</rdf:li></rdf:Bag></dc:subject>
   <digiKam:TagsList><rdf:Seq><rdf:li>자동/풍경</rdf:li></rdf:Seq></digiKam:TagsList>
   <Iptc4xmpExt:PersonInImage><rdf:Bag><rdf:li>홍길동</rdf:li></rdf:Bag></Iptc4xmpExt:PersonInImage>
   <xmp:Rating>5</xmp:Rating>
   <mwg-rs:Regions rdf:parseType="Resource">
    <mwg-rs:AppliedToDimensions stDim:h="64" stDim:w="64" stDim:unit="pixel"/>
    <mwg-rs:RegionList><rdf:Bag><rdf:li rdf:parseType="Resource">
      <mwg-rs:Area stArea:h="0.250000" stArea:w="0.250000" stArea:x="0.500000" stArea:y="0.400000" stArea:unit="normalized"/>
      <mwg-rs:Name>홍길동</mwg-rs:Name>
      <mwg-rs:Rotation>0.0</mwg-rs:Rotation>
      <mwg-rs:Type>Face</mwg-rs:Type>
    </rdf:li></rdf:Bag></mwg-rs:RegionList>
   </mwg-rs:Regions>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""


def make_image(path: Path, seed: int, fmt: str = "JPEG", size=(64, 64)) -> None:
    """seed 마다 내용이 다른 합성 이미지."""
    rnd = random.Random(seed)
    img = Image.new("RGB", size)
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(size[0] * size[1])])
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "HEIF":
        import pillow_heif
        pillow_heif.register_heif_opener()
    img.save(path, format=fmt)


def touch(path: Path, data: bytes = b"") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def build_tree(root: Path) -> dict[str, str]:
    """반환: 의미 이름 -> 루트 기준 상대경로(원래 표기)."""
    n = iter(range(1, 1000))
    y = root / "2025"
    r: dict[str, str] = {}

    def rel(p: Path) -> str:
        return str(p.relative_to(root))

    # 1. HEIC + osxphotos xmp + 라이브 MOV + AAE
    try:
        make_image(y / "IMG_0001.HEIC", next(n), "HEIF")
    except Exception:                                   # pillow-heif 가 없으면 JPEG 로 대체
        make_image(y / "IMG_0001.HEIC", next(n), "JPEG")
    (y / "IMG_0001.HEIC.xmp").write_text(XMP_OSXPHOTOS, "utf-8")
    touch(y / "IMG_0001.MOV")
    touch(y / "IMG_0001.AAE", b"<plist/>")
    r["heic"] = rel(y / "IMG_0001.HEIC")
    # 2. JPG + 편집본(IMG_E0002) + AAE
    make_image(y / "IMG_0002.JPG", next(n))
    make_image(y / "IMG_E0002.JPG", next(n))
    touch(y / "IMG_0002.AAE", b"<plist/>")
    r["jpg2"] = rel(y / "IMG_0002.JPG")
    # 3. RAW + JPG
    make_image(y / "IMG_0003.JPG", next(n))
    touch(y / "IMG_0003.DNG", b"raw-bytes")
    r["jpg3"] = rel(y / "IMG_0003.JPG")
    # 4. ` (1)` 접미: 같은 stem 이어도 라이브 짝 안 지음
    make_image(y / "IMG_0005 (1).JPG", next(n))
    touch(y / "IMG_0005 (1).MOV", b"mov-dup")
    # 5. xmp 두 종류 (파일명.확장자.xmp + stem.xmp)
    make_image(y / "IMG_0006.JPG", next(n))
    (y / "IMG_0006.JPG.xmp").write_text(XMP_OSXPHOTOS, "utf-8")
    (y / "IMG_0006.xmp").write_text(XMP_OSXPHOTOS, "utf-8")
    # 6. 대소문자 섞인 이름
    make_image(y / "img_0007.jpg", next(n))
    touch(y / "IMG_0007.AAE", b"<plist/>")
    touch(y / "IMG_0007.mov", b"live-bytes")
    # 7. PNG · 단독 동영상 · 짝 없는 xmp
    make_image(y / "shot.png", next(n), "PNG")
    touch(y / "Clip.mp4", b"video-bytes")
    touch(y / "lonely.xmp", XMP_OSXPHOTOS.encode("utf-8"))
    # 8. 연도 안 _phone 은 포함
    make_image(y / "_phone" / "2025-03" / "a.jpg", next(n))
    r["phone"] = rel(y / "_phone" / "2025-03" / "a.jpg")
    # 9. 제외되는 것들
    make_image(y / "_휴지통" / "x.jpg", next(n))
    make_image(y / "sub" / "_휴지통" / "y.jpg", next(n))
    make_image(y / "sub" / "z.jpg", next(n))
    touch(y / "._IMG.jpg", b"appledouble")
    touch(y / ".DS_Store", b"x")
    make_image(y / ".hidden" / "h.jpg", next(n))
    r["sub_z"] = rel(y / "sub" / "z.jpg")
    # 10. 루트 직속 _albums (기본 제외) · 다른 연도 · NFD 한글 이름 · 루트 파일
    make_image(root / "_albums" / "b.jpg", next(n))
    make_image(root / "2024" / "plain.jpg", next(n))
    nfd = unicodedata.normalize("NFD", "한글사진.jpg")
    make_image(root / "2024" / nfd, next(n))
    (root / "2024" / unicodedata.normalize("NFC", "한글사진.jpg.xmp")).write_text(XMP_OSXPHOTOS, "utf-8")
    make_image(root / "top.jpg", next(n))
    return r


def _img(path: Path, seed: int) -> None:
    try:
        make_image(path, seed, "HEIF" if path.suffix.lower() in (".heic", ".heif") else "JPEG")
    except Exception:                                   # pillow-heif 가 없으면 JPEG 바이트로 대체
        make_image(path, seed, "JPEG")


def build_osx_tree(root: Path, sub: str = "osx") -> dict[str, str]:
    """실제 내보내기 이름 형태(F10) — osxphotos `--filename "{created.strftime,%Y%m%d_%H%M%S}_{original_name}"`,
    편집본 기본 `_edited` 접미, 사이드카 `<파일명>.xmp`, HFS+ ` (1)` 접미, 되돌리기 ` (tidy-N)` 접미.
    출처: brain public/development/knowledge/icloud-photo-archive-workflow.md. 반환: 의미 이름 -> 상대경로."""
    d = root / sub
    r: dict[str, str] = {}
    n = iter(range(500, 600))

    def rel(p: Path) -> str:
        return str(p.relative_to(root))

    # A. 원본 HEIC + xmp + 라이브 MOV, osxphotos 편집본 `_edited.jpeg` + xmp + 편집본 라이브 MOV
    a = "20250503_142209_IMG_1234"
    _img(d / f"{a}.HEIC", next(n))
    (d / f"{a}.HEIC.xmp").write_text(XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", ""), "utf-8")
    touch(d / f"{a}.mov", b"live-orig")
    _img(d / f"{a}_edited.jpeg", next(n))
    (d / f"{a}_edited.jpeg.xmp").write_text(XMP_OSXPHOTOS.replace("<xmp:Rating>5</xmp:Rating>", ""), "utf-8")
    touch(d / f"{a}_edited.mov", b"live-edit")
    r["osx_orig"], r["osx_edited"] = rel(d / f"{a}.HEIC"), rel(d / f"{a}_edited.jpeg")
    # B. 접두사 있는 사진 앱 편집본 `..._IMG_E5678.JPG` ↔ `..._IMG_5678.HEIC`
    b = "20250503_142210_IMG_5678"
    _img(d / f"{b}.HEIC", next(n))
    _img(d / "20250503_142210_IMG_E5678.JPG", next(n))
    r["pre_orig"], r["pre_edit"] = rel(d / f"{b}.HEIC"), rel(d / "20250503_142210_IMG_E5678.JPG")
    # C. HFS+ 이름 충돌 ` (1)` — 다른 사진, 라이브 짝 안 지음
    c = "20250503_142211_IMG_9999"
    _img(d / f"{c}.HEIC", next(n))
    _img(d / f"{c} (1).HEIC", next(n))
    touch(d / f"{c} (1).mov", b"mov-dup")
    r["hfs_a"], r["hfs_b"] = rel(d / f"{c}.HEIC"), rel(d / f"{c} (1).HEIC")
    # D. 되돌리기 접미사가 붙은 묶음 `IMG_1 (tidy-2).HEIC` + `IMG_E1 (tidy-2).HEIC`
    _img(d / "IMG_1 (tidy-2).HEIC", next(n))
    _img(d / "IMG_E1 (tidy-2).HEIC", next(n))
    r["tidy_orig"], r["tidy_edit"] = rel(d / "IMG_1 (tidy-2).HEIC"), rel(d / "IMG_E1 (tidy-2).HEIC")
    # E. 편집본에만 접미사(원본은 그대로)
    _img(d / "IMG_0009.HEIC", next(n))
    _img(d / "IMG_E0009 (tidy-3).JPG", next(n))
    r["tidy_only_orig"], r["tidy_only_edit"] = rel(d / "IMG_0009.HEIC"), rel(d / "IMG_E0009 (tidy-3).JPG")
    return r


@pytest.fixture
def osx_tree(root):
    return root, build_osx_tree(root)


@pytest.fixture
def root(tmp_path) -> Path:
    p = tmp_path / "사진"
    p.mkdir()
    return p


@pytest.fixture
def tree(root):
    return root, build_tree(root)


@pytest.fixture
def db(root):
    from phototidy.db import open_db
    d = open_db(root, backup=False)
    yield d
    d.close()


def listing(root: Path, sub: str) -> list[str]:
    return sorted(os.listdir(root / sub))


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch):
    """서버의 '마지막 루트' 기억(F4)이 실제 앱 폴더(.state.nosync)에 테스트 경로를 남기지 않게."""
    monkeypatch.setenv("PHOTOTIDY_STATE_DIR", str(tmp_path / "state.nosync"))
