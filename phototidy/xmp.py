"""XMP 사이드카 읽기 · 안전 쓰기(P4) · 추가값 되돌리기.

순수 파일 모듈 — DB 를 import 하지 않는다. DB 기록(xmp_batches / xmp_writes)은 호출자가 하며,
이 모듈은 반환값(WriteResult.to_dict())으로 필요한 정보를 준다.

호출자 몫(이 모듈은 판단하지 않는다):
- 쓰기·미리보기 대상에서 moves 가 done 이거나 gone 인 항목을 제외하는 것.
- 사진 파일 자체는 읽지도 쓰지도 않는다(P3). orientation 은 호출자가 DB 에서 넘긴다.
- 쓰기 묶음(batch)의 backup_dir / trash_dir 경로 결정, DB 기록.

기반: spike `xmp_sidecar.py`. 좌표: mwg-rs stArea x,y = 영역 중심, w,h = 크기, 0~1 정규화.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .db import fullfsync, fullfsync_dir

NS = {
    "x": "adobe:ns:meta/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "dc": "http://purl.org/dc/elements/1.1/",
    "photoshop": "http://ns.adobe.com/photoshop/1.0/",
    "Iptc4xmpExt": "http://iptc.org/std/Iptc4xmpExt/2008-02-29/",
    "digiKam": "http://www.digikam.org/ns/1.0/",
    "xmp": "http://ns.adobe.com/xap/1.0/",
    "exif": "http://ns.adobe.com/exif/1.0/",
    "lr": "http://ns.adobe.com/lightroom/1.0/",
    "mwg-rs": "http://www.metadataworkinggroup.com/schemas/regions/",
    "stArea": "http://ns.adobe.com/xmp/sType/Area#",
    "stDim": "http://ns.adobe.com/xap/1.0/sType/Dimensions#",
    "MP": "http://ns.microsoft.com/photo/1.2/",
    "MPRI": "http://ns.microsoft.com/photo/1.2/t/RegionInfo#",
    "MPReg": "http://ns.microsoft.com/photo/1.2/t/Region#",
}
R = "{%s}" % NS["rdf"]
IOU_CONFLICT = 0.3
COORD_TOL = 1e-5  # 되돌리기에서 영역 좌표 일치 판단(쓸 때 소수 6자리로 반올림)

XPACKET_BEGIN = '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>'
XPACKET_END = '<?xpacket end="w"?>'
_RE_XP_BEGIN = re.compile(r"<\?xpacket begin=.*?\?>", re.S)
_RE_XP_END = re.compile(r"<\?xpacket end=.*?\?>", re.S)
# osxphotos 템플릿은 mwg-rs:Name 을 이스케이프하지 않는다 → 엔티티가 아닌 맨 '&' 만 &amp; 로 고쳐 읽는다.
_RE_BARE_AMP = re.compile(r"&(?!(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#x[0-9A-Fa-f]+);)")


def q(prefix: str, local: str) -> str:
    return "{%s}%s" % (NS[prefix], local)


def _nfc(s: str | None) -> str:
    return unicodedata.normalize("NFC", (s or "").strip())


def _fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


# ---------------------------------------------------------------- 데이터 형


@dataclass
class Region:
    name: str
    x: float  # 중심 x (정규화, 원문 그대로)
    y: float  # 중심 y
    w: float
    h: float
    type: str = "Face"

    def rect(self) -> tuple[float, float, float, float]:
        return (self.x - self.w / 2, self.y - self.h / 2, self.x + self.w / 2, self.y + self.h / 2)


@dataclass
class XmpInfo:
    persons: list[str] = field(default_factory=list)
    regions: list[Region] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    rating: int | None = None
    gps: tuple[float, float] | None = None
    ok: bool = True
    error: str | None = None


@dataclass
class WritePlan:
    photo_path: Path
    target: Path  # 쓸 사이드카(없으면 새로 만들 경로)
    target_exists: bool
    orientation: int
    add_persons: list[str] = field(default_factory=list)
    add_regions: list[Region] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    regions_ignored: bool = False  # Orientation≠1 이라 Regions 를 무시함
    error: str | None = None  # 대상 사이드카 파싱 실패 등 — 쓰지 않는다(보호)
    # apply_write 가 쓰기 직전 다시 계산하려고 보관하는 원 요청
    requested_persons: list[str] = field(default_factory=list)
    requested_regions: list[Region] = field(default_factory=list)
    dims: tuple[int, int] | None = None

    @property
    def nothing_to_write(self) -> bool:
        return not self.add_persons and not self.add_regions


@dataclass
class WriteResult:
    ok: bool
    path: Path | None
    created: bool = False
    added_values: list[dict] = field(default_factory=list)  # JSON 직렬화 가능, 되돌리기용
    conflicts: list[dict] = field(default_factory=list)
    backup_path: Path | None = None
    error: str | None = None
    sha256: str | None = None      # F12: 쓴 뒤 사이드카 내용 — 되돌릴 때 달라졌으면 값을 빼지 않는다
    mtime_ns: int | None = None    # F12: 쓴 뒤 mtime(기록용)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["path"] = str(self.path) if self.path else None
        d["backup_path"] = str(self.backup_path) if self.backup_path else None
        return d


@dataclass
class UndoResult:
    ok: bool
    path: Path | None
    action: str = ""  # "moved_to_trash" | "removed_values" | "noop" | "missing" | "failed"
    removed: list[dict] = field(default_factory=list)
    trashed_to: Path | None = None
    error: str | None = None
    sha256: str | None = None      # F12: removed_values 뒤 사이드카 내용


# ---------------------------------------------------------------- 경로


def new_sidecar_path(photo_path) -> Path:
    p = Path(photo_path)
    return p.with_name(p.name + ".xmp")


def sidecar_paths(photo_path) -> list[Path]:
    """존재하는 사이드카. 순서: `<파일명>.xmp`(osxphotos 기본) → `<stem>.xmp`. 대소문자 무시·NFC 비교."""
    p = Path(photo_path)
    want = [_fold(p.name + ".xmp"), _fold(p.stem + ".xmp")]
    try:
        entries = os.listdir(p.parent)
    except OSError:
        return []
    found: dict[int, Path] = {}
    for e in sorted(entries):
        if e.startswith("._"):
            continue
        f = _fold(e)
        for i, w in enumerate(want):
            if f == w and i not in found:
                found[i] = p.parent / e
    return [found[i] for i in sorted(found)]


# ---------------------------------------------------------------- 파싱


def _register_all(text: str) -> None:
    try:
        for _ev, (prefix, uri) in ET.iterparse(io.BytesIO(text.encode("utf-8")), events=("start-ns",)):
            if prefix and prefix != "xml":
                try:
                    ET.register_namespace(prefix, uri)
                except ValueError:
                    pass
    except ET.ParseError:
        pass
    for p, u in NS.items():
        ET.register_namespace(p, u)


def _read_text(path) -> str:
    return Path(path).read_bytes().decode("utf-8-sig")


def _parse_text(text: str) -> ET.Element:
    text = _RE_BARE_AMP.sub("&amp;", text)
    _register_all(text)
    root = ET.fromstring(text.encode("utf-8"))
    if root.tag not in (q("x", "xmpmeta"), R + "RDF"):
        raise ValueError("XMP 루트가 아님: %s" % root.tag)
    return root


def _rdf(root: ET.Element) -> ET.Element:
    if root.tag == R + "RDF":
        return root
    rdf = root.find(R + "RDF")
    if rdf is None:
        raise ValueError("rdf:RDF 없음")
    return rdf


def _val(el: ET.Element | None, tag: str) -> str | None:
    """자식 요소 텍스트, 없으면 속성형 표기."""
    if el is None:
        return None
    c = el.find(tag)
    if c is not None and c.text is not None and c.text.strip():
        return c.text.strip()
    a = el.attrib.get(tag)
    return a.strip() if a is not None else None


def _list_values(root: ET.Element, tag: str) -> list[str]:
    out: list[str] = []
    for el in root.iter(tag):
        for li in el.iter(R + "li"):
            v = _nfc(li.text)
            if v:
                out.append(v)
        if el.text and el.text.strip() and el.find(R + "Bag") is None and el.find(R + "Seq") is None:
            out.append(_nfc(el.text))  # 단일값 표기
    return out


def _find_scalar(root: ET.Element, tag: str) -> str | None:
    for el in root.iter(tag):
        if el.text and el.text.strip():
            return el.text.strip()
    for el in root.iter():
        if tag in el.attrib and el.attrib[tag].strip():
            return el.attrib[tag].strip()
    return None


def _fnum(s: str | None) -> float:
    try:
        return float(s) if s is not None else 0.0
    except ValueError:
        return 0.0


def _parse_gps_coord(s: str | None, ref: str | None) -> float | None:
    """'37,33.99N' · '37,33,12N' · '37.5' → 십진 도. 참조(N/S/E/W)는 값 끝 또는 별도 요소."""
    if not s:
        return None
    s = s.strip()
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)(?:,(\d+(?:\.\d+)?))?(?:,(\d+(?:\.\d+)?))?\s*([NSEWnsew])?", s)
    if not m:
        return None
    deg, mi, sec, hemi = m.groups()
    v = abs(float(deg)) + (float(mi) / 60 if mi else 0) + (float(sec) / 3600 if sec else 0)
    neg = float(deg) < 0
    h = (hemi or (ref or "").strip()[:1]).upper()
    if h in ("S", "W"):
        neg = True
    return -v if neg else v


def _regions(root: ET.Element) -> list[Region]:
    out: list[Region] = []
    for regs in root.iter(q("mwg-rs", "Regions")):
        for li in regs.iter(R + "li"):
            area = li.find(q("mwg-rs", "Area"))
            if area is None:
                continue
            g = lambda k: _fnum(_val(area, q("stArea", k)))  # noqa: E731
            out.append(Region(
                name=_nfc(_val(li, q("mwg-rs", "Name"))),
                x=g("x"), y=g("y"), w=g("w"), h=g("h"),
                type=_val(li, q("mwg-rs", "Type")) or "",
            ))
    return out


def _info_from_root(root: ET.Element) -> XmpInfo:
    kw: list[str] = []
    for tag in (q("dc", "subject"), q("digiKam", "TagsList")):
        for v in _list_values(root, tag):
            if v not in kw:
                kw.append(v)
    rating = None
    rs = _find_scalar(root, q("xmp", "Rating"))
    if rs is not None:
        try:
            rating = int(float(rs))
        except ValueError:
            rating = None
    gps = None
    la = _parse_gps_coord(_find_scalar(root, q("exif", "GPSLatitude")), _find_scalar(root, q("exif", "GPSLatitudeRef")))
    lo = _parse_gps_coord(_find_scalar(root, q("exif", "GPSLongitude")), _find_scalar(root, q("exif", "GPSLongitudeRef")))
    if la is not None and lo is not None:
        gps = (la, lo)
    return XmpInfo(
        persons=_list_values(root, q("Iptc4xmpExt", "PersonInImage")),
        regions=_regions(root),
        keywords=kw, rating=rating, gps=gps,
    )


def read_xmp(path) -> XmpInfo | None:
    """파일이 없으면 None. 읽기·파싱 실패 → ok=False(호출자는 "보호"로 취급)."""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return _info_from_root(_parse_text(_read_text(p)))
    except Exception as e:  # noqa: BLE001 — 어떤 실패든 보호 처리
        return XmpInfo(ok=False, error="%s: %s" % (type(e).__name__, e))


# ---------------------------------------------------------------- 검증용 지문


def _fingerprint(root: ET.Element, path: str = "") -> set[tuple[str, str]]:
    """(경로, 값) 집합. rdf:li 는 인덱스 없이 'li'. 속성은 경로@속성."""
    out: set[tuple[str, str]] = set()

    def walk(el: ET.Element, path: str) -> None:
        name = "li" if el.tag == R + "li" else el.tag
        p = path + "/" + name
        t = (el.text or "").strip()
        if t:
            out.add((p, t))
        for k, v in el.attrib.items():
            out.add((p + "@" + k, v))
        for c in el:
            walk(c, p)

    walk(root, path)
    return out


# ---------------------------------------------------------------- 계획


def _iou(a: Region, b: Region) -> float:
    ax0, ay0, ax1, ay1 = a.rect()
    bx0, by0, bx1, by1 = b.rect()
    iw = min(ax1, bx1) - max(ax0, bx0)
    ih = min(ay1, by1) - max(ay0, by0)
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    union = a.w * a.h + b.w * b.h - inter
    return inter / union if union > 0 else 0.0


def plan_write(photo_path, add_persons, add_regions, orientation: int, *, dims: tuple[int, int] | None = None) -> WritePlan:
    """무엇을 쓸지 계산한다(파일은 건드리지 않음).

    - 대상 사이드카: 존재하는 `<파일명>.xmp` → `<stem>.xmp` 순, 없으면 `new_sidecar_path`.
    - 이미 있는 값(모든 동반 사이드카 기준, NFC)은 추가 안 함. 이름 없는 기존 Region 은 건드리지 않음.
    - orientation != 1 이면 regions 무시(PersonInImage 만).
    - 같은 영역(IoU>=0.3)에 다른 이름이 있으면 그 Region 은 쓰지 않고 conflicts 에. 그 이름이 다른 Region 으로도
      안 쓰이면 PersonInImage 추가도 같이 뺀다.
    - 쓰기 대상 판단(moves done/gone 제외)은 호출자 몫.
    """
    photo = Path(photo_path)
    req_p = [n for n in (_nfc(x) for x in add_persons) if n]
    req_r = [Region(_nfc(r.name), r.x, r.y, r.w, r.h, r.type or "Face") for r in add_regions if _nfc(r.name)]
    existing_paths = sidecar_paths(photo)
    target = existing_paths[0] if existing_paths else new_sidecar_path(photo)
    plan = WritePlan(photo_path=photo, target=target, target_exists=bool(existing_paths),
                     orientation=orientation, requested_persons=req_p, requested_regions=req_r, dims=dims)

    have_persons: set[str] = set()
    have_regions: list[Region] = []
    for i, sp in enumerate(existing_paths):
        info = read_xmp(sp)
        if info is None or not info.ok:
            if i == 0:
                plan.error = "사이드카 파싱 실패: %s (%s)" % (sp.name, info.error if info else "읽기 실패")
                return plan
            continue  # 다른 동반 사이드카는 중복 판단에만 쓰므로 실패해도 무시
        if i == 0:
            try:
                has_comment = "<!--" in _read_text(sp)
            except OSError:
                has_comment = False
            if has_comment:                                    # 다시 쓰면 주석이 사라진다 — 보호
                plan.error = "comments"
                return plan
        have_persons.update(info.persons)
        have_regions.extend(info.regions)

    accepted: list[Region] = []
    if orientation == 1:
        for r in req_r:
            same = any(e.name and _fold(e.name) == _fold(r.name) and _iou(e, r) >= IOU_CONFLICT for e in have_regions + accepted)
            if same:
                continue
            clash = next((e for e in have_regions + accepted
                          if e.name and _fold(e.name) != _fold(r.name) and _iou(e, r) >= IOU_CONFLICT), None)
            if clash is not None:
                plan.conflicts.append({"name": r.name, "existing_name": clash.name, "iou": round(_iou(clash, r), 3),
                                       "x": r.x, "y": r.y, "w": r.w, "h": r.h})
                continue
            accepted.append(r)
    elif req_r:
        plan.regions_ignored = True

    conflicted = {_fold(c["name"]) for c in plan.conflicts}
    accepted_names = {_fold(r.name) for r in accepted}
    seen = {_fold(n) for n in have_persons}
    for n in req_p:
        f = _fold(n)
        if f in seen:
            continue
        if f in conflicted and f not in accepted_names:
            continue
        seen.add(f)
        plan.add_persons.append(n)
    plan.add_regions = accepted
    return plan


# ---------------------------------------------------------------- 병합(추가)


def _fmt(v: float) -> str:
    return f"{v:.6f}"


def _new_description(rdf: ET.Element) -> ET.Element:
    return ET.SubElement(rdf, R + "Description", {R + "about": ""})


def _box(el: ET.Element, default: str) -> ET.Element:
    for t in ("Bag", "Seq", "Alt"):
        b = el.find(R + t)
        if b is not None:
            return b
    return ET.SubElement(el, R + default)


def _add_persons(root: ET.Element, rdf: ET.Element, names: list[str]) -> list[dict]:
    if not names:
        return []
    tag = q("Iptc4xmpExt", "PersonInImage")
    el = next(iter(root.iter(tag)), None)
    if el is None:
        el = ET.SubElement(_new_description(rdf), tag)
    box = _box(el, "Bag")
    have = {_fold(_nfc(li.text)) for li in box.findall(R + "li")}
    added = []
    for n in names:
        if _fold(n) in have:
            continue
        ET.SubElement(box, R + "li").text = n
        have.add(_fold(n))
        added.append({"kind": "person", "name": n})
    return added


def _add_regions(root: ET.Element, rdf: ET.Element, regions: list[Region], dims) -> list[dict]:
    if not regions:
        return []
    regs = next(iter(root.iter(q("mwg-rs", "Regions"))), None)
    if regs is None:
        regs = ET.SubElement(_new_description(rdf), q("mwg-rs", "Regions"), {R + "parseType": "Resource"})
        if dims:
            ad = ET.SubElement(regs, q("mwg-rs", "AppliedToDimensions"), {R + "parseType": "Resource"})
            ET.SubElement(ad, q("stDim", "h")).text = str(int(dims[1]))
            ET.SubElement(ad, q("stDim", "w")).text = str(int(dims[0]))
            ET.SubElement(ad, q("stDim", "unit")).text = "pixel"
    rl = regs.find(q("mwg-rs", "RegionList"))
    if rl is None:
        rl = ET.SubElement(regs, q("mwg-rs", "RegionList"))
    bag = _box(rl, "Bag")
    added = []
    for r in regions:
        li = ET.SubElement(bag, R + "li", {R + "parseType": "Resource"})
        a = ET.SubElement(li, q("mwg-rs", "Area"), {R + "parseType": "Resource"})
        vals = {k: round(getattr(r, k), 6) for k in ("h", "w", "x", "y")}
        for k in ("h", "w", "x", "y"):
            ET.SubElement(a, q("stArea", k)).text = _fmt(vals[k])
        ET.SubElement(a, q("stArea", "unit")).text = "normalized"
        ET.SubElement(li, q("mwg-rs", "Name")).text = r.name
        ET.SubElement(li, q("mwg-rs", "Type")).text = r.type or "Face"
        added.append({"kind": "region", "name": r.name, "x": vals["x"], "y": vals["y"],
                      "w": vals["w"], "h": vals["h"], "type": r.type or "Face"})
    return added


def _serialize(root: ET.Element, begin: str | None, end: str | None) -> str:
    ET.indent(root, space=" ")
    body = ET.tostring(root, encoding="unicode")
    head = (begin + "\n") if begin else ""
    tail = ("\n" + end) if end else ""
    return head + body + tail + "\n"


def _empty_doc() -> ET.Element:
    root = ET.Element(q("x", "xmpmeta"), {q("x", "xmptk"): "phototidy"})
    ET.SubElement(root, R + "RDF")
    return root


def _write_atomic(target: Path, text: str, verify, mode: int | None, exclusive: bool = False) -> None:
    """같은 폴더 임시 파일(`._tmp-*.xmp` — 스캐너가 무시하는 이름)에 쓰고 verify(tmp_path) 통과 시 os.replace.

    exclusive=True(새 사이드카 생성): os.link(tmp, target) 으로 "이미 있으면 실패"를 원자적으로 보장하고
    tmp 는 지운다(FileExistsError 는 호출자에게 전달). 하드링크가 안 되는 파일시스템이면 O_CREAT|O_EXCL 로
    자리를 잡은 뒤 os.replace.
    """
    fd, tmp = tempfile.mkstemp(prefix="._tmp-", suffix=".xmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            fullfsync(f.fileno())                    # F10: 이동 쪽과 같은 F_FULLFSYNC
        verify(Path(tmp))
        if mode is not None:
            os.chmod(tmp, mode)
        if exclusive:
            linked = False
            try:
                os.link(tmp, target)
                linked = True
            except FileExistsError:
                raise
            except OSError:
                linked = False
            if linked:
                try:
                    os.unlink(tmp)                   # 링크는 이미 성공 — tmp 정리 실패는 쓰기 실패가 아님(F4)
                except OSError:
                    pass
            else:
                fd2 = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)   # 이미 있으면 FileExistsError
                os.close(fd2)
                try:
                    os.replace(tmp, target)
                except BaseException:
                    try:                             # 우리가 잡아 둔 빈 자리 파일은 치운다
                        if os.path.getsize(target) == 0:
                            os.unlink(target)
                    except OSError:
                        pass
                    raise
        else:
            os.replace(tmp, target)
        fullfsync_dir(target.parent)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _backup_copy(src: Path, backup_dir: Path, root=None) -> Path:
    """백업 복사. root 를 주고 src 가 그 아래면 `backup_dir/<루트 기준 상대경로>`(P4 명세 구조),
    아니면 `backup_dir/<파일명>`. 같은 자리에 이미 있으면 `-2`, `-3` … 접미(겹침 접미사)."""
    dst = Path(backup_dir) / src.name
    if root is not None:
        try:
            dst = Path(backup_dir) / Path(os.path.abspath(src)).relative_to(os.path.abspath(root))
        except ValueError:
            pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    base = dst
    n = 2
    while dst.exists():
        dst = base.parent / ("%s-%d%s" % (base.stem, n, base.suffix))
        n += 1
    shutil.copy2(src, dst)
    fullfsync(dst)
    return dst


def apply_write(plan: WritePlan, backup_dir: Path, root=None) -> WriteResult:
    """plan 을 실제로 쓴다. 원본은 실패 시 그대로.

    순서: 쓰기 직전 계획 재계산(그 사이 파일이 바뀌었을 수 있음) → 기존 사이드카 백업 복사
    → 병합(추가만) → 임시 파일 → 재파싱 → 보존 검증(쓰기 전 (경로,값) ⊆ 쓰기 후, 추가분 확인) → os.replace.
    쓰기 대상 판단(이동 done/gone 제외)은 호출자 몫.
    """
    fresh = plan_write(plan.photo_path, plan.requested_persons, plan.requested_regions, plan.orientation, dims=plan.dims)
    if fresh.error:
        return WriteResult(ok=False, path=fresh.target, error=fresh.error)
    if fresh.nothing_to_write:
        return WriteResult(ok=True, path=fresh.target, created=False, conflicts=fresh.conflicts)
    target = fresh.target
    backup = None
    try:
        if fresh.target_exists:
            backup = _backup_copy(target, Path(backup_dir), root)
            text = _read_text(target)
            root = _parse_text(text)
            mb = _RE_XP_BEGIN.search(text)
            begin = mb.group(0) if mb else None
            m_end = list(_RE_XP_END.finditer(text))
            end = m_end[-1].group(0) if m_end else None
            before = _fingerprint(root)
            mode = target.stat().st_mode & 0o7777
        else:
            root, begin, end, before, mode = _empty_doc(), XPACKET_BEGIN, XPACKET_END, set(), None
        rdf = _rdf(root)
        added = _add_persons(root, rdf, fresh.add_persons) + _add_regions(root, rdf, fresh.add_regions, fresh.dims)
        _register_all("")  # 기본 접두 등록(새 문서용; 기존 문서는 파싱 때 등록됨)
        new_text = _serialize(root, begin, end)

        def verify(tmp: Path) -> None:
            after_root = _parse_text(_read_text(tmp))
            missing = before - _fingerprint(after_root)
            if missing:
                raise ValueError("보존 검증 실패(사라진 값 %d개): %s" % (len(missing), sorted(missing)[:3]))
            info = _info_from_root(after_root)
            for a in added:
                if a["kind"] == "person" and not any(_fold(a["name"]) == _fold(p) for p in info.persons):
                    raise ValueError("추가한 인물이 다시 읽히지 않음: %s" % a["name"])
                if a["kind"] == "region" and not any(
                        _fold(r.name) == _fold(a["name"]) and abs(r.x - a["x"]) < COORD_TOL and abs(r.y - a["y"]) < COORD_TOL
                        for r in info.regions):
                    raise ValueError("추가한 영역이 다시 읽히지 않음: %s" % a["name"])

        if not fresh.target_exists:
            # 만드는 사이에 누가 같은 이름을 만들었으면 덮어쓰지 않는다
            if sidecar_paths(plan.photo_path):
                return WriteResult(ok=False, path=target, error="사이드카가 그 사이 생김, 다시 시도")
        _write_atomic(target, new_text, verify, mode, exclusive=not fresh.target_exists)
    except FileExistsError:
        return WriteResult(ok=False, path=target, conflicts=fresh.conflicts,
                           error="사이드카가 그 사이 생김, 다시 시도")
    except Exception as e:  # noqa: BLE001
        return WriteResult(ok=False, path=target, backup_path=backup, conflicts=fresh.conflicts,
                           error="%s: %s" % (type(e).__name__, e))
    sha, mt = _stamp(target)
    return WriteResult(ok=True, path=target, created=not fresh.target_exists, added_values=added,
                       conflicts=fresh.conflicts, backup_path=backup, sha256=sha, mtime_ns=mt)


def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _stamp(path: Path) -> tuple[str | None, int | None]:
    try:
        return file_sha256(path), os.stat(path).st_mtime_ns
    except OSError:
        return None, None


# ---------------------------------------------------------------- 되돌리기


_STRUCT_ATTRS = {R + "about": "", R + "parseType": None}   # 비어 있으면 떼도 되는 구조 속성(None = 값 무관)


def _prune(parent_map: dict, el: ET.Element, gone: set[tuple[str, str]] | None = None) -> None:
    """el 이 비었으면 떼고, 부모도 비었으면 위로 반복(Description 까지).

    다른 속성(예: xmp:Rating="5")을 가진 요소는 비어 보여도 떼지 않는다. 뗀 컨테이너의 속성 지문은 gone 에
    넣어 보존 검증이 우리가 만든 컨테이너(쓰기 때 새로 만든 Description 등)를 허용하게 한다."""
    while True:
        par = parent_map.get(el)
        if par is None or len(el) or (el.text and el.text.strip()):
            return
        if el.tag == q("x", "xmpmeta") or el.tag == R + "RDF":
            return
        if any(k not in _STRUCT_ATTRS or (_STRUCT_ATTRS[k] is not None and v != _STRUCT_ATTRS[k])
               for k, v in el.attrib.items()):
            return
        if gone is not None:
            gone |= _fingerprint(el, _path_of(parent_map, el))
        par.remove(el)
        el = par


def _path_of(parent_map: dict, el: ET.Element) -> str:
    """el 의 부모까지의 지문 경로 접두."""
    names = []
    cur = parent_map.get(el)
    while cur is not None:
        names.append("li" if cur.tag == R + "li" else cur.tag)
        cur = parent_map.get(cur)
    return "".join("/" + n for n in reversed(names))


def _remove_added(root: ET.Element, added: list[dict]) -> tuple[list[dict], set[tuple[str, str]]]:
    parent_map = {c: p for p in root.iter() for c in p}
    removed: list[dict] = []
    gone: set[tuple[str, str]] = set()
    for a in added:
        if a.get("kind") == "person":
            tag = q("Iptc4xmpExt", "PersonInImage")
            for el in list(root.iter(tag)):
                for li in list(el.iter(R + "li")):
                    if _fold(_nfc(li.text)) == _fold(a["name"]):
                        par = parent_map[li]
                        gone |= _fingerprint(li, _path_of(parent_map, li))
                        par.remove(li)
                        _prune(parent_map, par, gone)
                        removed.append(a)
                        break
                if a in removed:
                    break
        elif a.get("kind") == "region":
            done = False
            for regs in list(root.iter(q("mwg-rs", "Regions"))):
                for li in list(regs.iter(R + "li")):
                    area = li.find(q("mwg-rs", "Area"))
                    if area is None:
                        continue
                    g = lambda k: _fnum(_val(area, q("stArea", k)))  # noqa: E731
                    if (_fold(_nfc(_val(li, q("mwg-rs", "Name")))) == _fold(a["name"])
                            and all(abs(g(k) - a[k]) < COORD_TOL for k in ("x", "y", "w", "h"))):
                        par = parent_map[li]
                        gone |= _fingerprint(li, _path_of(parent_map, li))
                        par.remove(li)
                        _prune(parent_map, par, gone)
                        removed.append(a)
                        done = True
                        break
                if done:
                    break
    return removed, gone


def _has_content(root: ET.Element) -> bool:
    """AppliedToDimensions 같은 구조 값을 빼고도 남은 텍스트 값이 있는가(속성 값은 구조로 본다)."""
    dims = q("mwg-rs", "AppliedToDimensions")

    def walk(el: ET.Element) -> bool:
        if el.tag == dims:
            return False
        if el.text and el.text.strip():
            return True
        return any(walk(c) for c in el)

    return walk(root)


def trash_dest(src, trash_dir, root=None) -> Path:
    """되돌릴 때 옮길 자리(겹침 접미 전). root 아래면 `trash_dir/<루트 기준 상대경로>`(F12 — 다른 폴더의 같은 이름과
    섞이지 않게), 아니면 `trash_dir/<파일명>`."""
    src, trash_dir = Path(src), Path(trash_dir)
    if root is not None:
        try:
            return trash_dir / Path(os.path.abspath(src)).relative_to(os.path.abspath(root))
        except ValueError:
            pass
    return trash_dir / src.name


def _trash_move(src: Path, trash_dir: Path, root=None) -> Path:
    base = trash_dest(src, trash_dir, root)
    base.parent.mkdir(parents=True, exist_ok=True)
    dst = base
    n = 2
    while dst.exists():
        dst = base.parent / ("%s-%d%s" % (base.stem, n, base.suffix))
        n += 1
    shutil.move(str(src), str(dst))
    return dst


def undo_write(result_record, trash_dir: Path, root=None, check_unchanged: bool = False) -> UndoResult:
    """apply_write 가 돌려준 기록(WriteResult 또는 to_dict() → JSON 왕복한 dict)로 되돌린다.

    - 새로 만든 사이드카(created): 그 뒤 다른 묶음이 값을 더하지 않았으면(= 추가값을 빼면 내용이 안 남으면)
      파일째 `trash_dir` 로 **이동**(삭제 금지). 다른 값이 얹혔으면 파일은 두고 이 묶음 값만 제거.
    - 기존 사이드카: `added_values` 만 제거. 제거 후에도 원래 값 ⊆ 결과를 검증하고 원자적으로 교체.
    - root 를 주면 휴지 자리가 `trash_dir/<루트 기준 상대경로>`(F12).
    - check_unchanged=True(F12, 묶음 되돌리기): 기록의 sha256 과 지금 사이드카 내용이 다르면 값을 빼지 않고
      실패(action="changed") — 그 사이 다른 앱이 고쳤을 수 있으니 캡틴 확인.
    """
    rec = result_record.to_dict() if isinstance(result_record, WriteResult) else dict(result_record)
    base_root = root                                     # 아래에서 root 는 XML 루트로 쓰임
    path = Path(rec["path"]) if rec.get("path") else None
    added = list(rec.get("added_values") or [])
    if path is None or not path.exists():
        return UndoResult(ok=True, path=path, action="missing")
    if not added:
        return UndoResult(ok=True, path=path, action="noop")
    if check_unchanged and rec.get("sha256"):
        try:
            now_sha = file_sha256(path)
        except OSError as e:
            return UndoResult(ok=False, path=path, action="failed", error="%s: %s" % (type(e).__name__, e))
        if now_sha != rec["sha256"]:
            return UndoResult(ok=False, path=path, action="changed",
                              error="기록한 뒤 사이드카가 바뀜(다른 앱이 고쳤을 수 있음) — 값을 빼지 않음, 확인 필요")
    try:
        text = _read_text(path)
        root = _parse_text(text)
        before = _fingerprint(root)
        before_info = _info_from_root(root)
        removed, gone = _remove_added(root, added)
        if not removed:
            return UndoResult(ok=True, path=path, action="noop")
        if rec.get("created") and not _has_content(root):
            return UndoResult(ok=True, path=path, action="moved_to_trash", removed=removed,
                              trashed_to=_trash_move(path, Path(trash_dir), base_root))
        m_end = list(_RE_XP_END.finditer(text))
        mb = _RE_XP_BEGIN.search(text)
        new_text = _serialize(root, mb.group(0) if mb else None, m_end[-1].group(0) if m_end else None)
        mode = path.stat().st_mode & 0o7777

        def verify(tmp: Path) -> None:
            after_root = _parse_text(_read_text(tmp))
            fp = _fingerprint(after_root)
            missing = (before - gone) - fp
            if missing:
                raise ValueError("되돌리기 보존 검증 실패(사라진 값 %d개): %s" % (len(missing), sorted(missing)[:3]))
            if fp - before:
                raise ValueError("되돌리기가 새 값을 만들었음")
            info = _info_from_root(after_root)
            if info.keywords != before_info.keywords or info.rating != before_info.rating or info.gps != before_info.gps:
                raise ValueError("되돌리기가 키워드·Rating·GPS 를 바꿨음")
            kept_names = [r.name for r in before_info.regions]
            for a in removed:
                if a["kind"] == "region":
                    kept_names.remove(a["name"])
            if sorted(r.name for r in info.regions) != sorted(kept_names):
                raise ValueError("되돌리기 후 영역 목록이 기대와 다름")

        _write_atomic(path, new_text, verify, mode)
    except Exception as e:  # noqa: BLE001
        return UndoResult(ok=False, path=path, action="failed", error="%s: %s" % (type(e).__name__, e))
    return UndoResult(ok=True, path=path, action="removed_values", removed=removed, sha256=_stamp(path)[0])
