"""범위 순회 · 동반 파일 묶기 · NFC 키 · qhash · gone/이어 붙임 (plan §5.3 §5.4 §12.3 §13).

1단계 = 범위 전체 나열(경로·크기·mtime·qhash — 가볍게). 메타·썸네일·품질은 T2 가 폴더 단위로 이어서.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterator

from . import config
from .db import MOVED_DONE_IDS_SQL, TidyDB

# ---------------------------------------------------------------- 이름 정규화


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def ckey(s: str) -> str:
    """동반 파일 비교 키: NFC + 대소문자 무시."""
    return nfc(s).casefold()


def split_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    return stem, ext.lower()


def is_excluded_dir(name: str) -> bool:
    """어느 깊이든 제외되는 폴더 이름인가 (숨김 · _organizer · _삭제예정 · _휴지통 · 시스템 폴더)."""
    if name.startswith(config.HIDDEN_PREFIX):
        return True
    return ckey(name) in config.EXCLUDE_DIR_NAMES


def is_ignored_file(name: str) -> bool:
    low = name.lower()
    return low in config.IGNORE_FILE_NAMES or name.startswith(config.IGNORE_FILE_PREFIXES)


# ---------------------------------------------------------------- 자료형


@dataclass
class FileEntry:
    rel: str            # 루트 기준 상대경로, 원래 표기
    name: str
    size: int
    mtime: int          # st_mtime_ns
    ext: str            # 소문자, 점 포함

    @property
    def folder(self) -> str:
        return os.path.dirname(self.rel)

    @property
    def rel_nfc(self) -> str:
        return nfc(self.rel)


@dataclass
class Group:
    rep: FileEntry
    kind: str                                   # photo | video | raw
    companions: list[tuple[FileEntry, str]] = field(default_factory=list)   # (entry, role)

    @property
    def has_xmp(self) -> bool:
        return any(r == "xmp" for _, r in self.companions)


@dataclass
class TreeResult:
    groups: list[Group]
    orphans: list[str]          # 짝 없는 xmp/aae 의 rel
    warnings: list[str]
    unreadable: list[str] = field(default_factory=list)   # 읽지 못했거나 없는 범위 폴더 rel (아래 행은 gone 판단 보류)


@dataclass
class ScanSummary:
    total: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    revived: int = 0                              # gone 이었다가 같은 경로로 다시 보임
    gone: int = 0
    rejoined: list[tuple[str, str]] = field(default_factory=list)   # (옛 rel, 새 rel)
    orphans: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "total": self.total, "new": self.new, "changed": self.changed,
            "unchanged": self.unchanged, "revived": self.revived, "gone": self.gone,
            "rejoined": [list(x) for x in self.rejoined],
            "orphans": self.orphans, "warnings": self.warnings,
        }


# ---------------------------------------------------------------- 범위


def list_top_folders(root: str) -> list[dict]:
    """시작 화면용: 루트 바로 아래 폴더 목록과 기본 체크 여부(`_` 시작 폴더는 해제, 숨김·제외 폴더는 안 보임)."""
    out = []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return out
    for e in entries:
        try:
            if not e.is_dir(follow_symlinks=False) or is_excluded_dir(e.name):
                continue
        except OSError:
            continue
        under = e.name.startswith("_")
        out.append({"rel": e.name, "default_checked": not (under and config.ROOT_UNDERSCORE_DEFAULT_OFF)})
    return out


class Scope:
    """스캔 범위. include=None 이면 루트 전체(루트 직속 `_` 폴더 제외), 목록이면 그 폴더들만(명시했으면 `_` 폴더도 포함)."""

    def __init__(self, include: list[str] | None = None):
        self.include = None
        if include is not None:
            parts = []
            for rel in include:
                p = [nfc(x) for x in nfc(rel).strip("/").split("/") if x]
                parts.append(p)
            # 다른 항목 안에 포함되는 항목은 제거
            keep = []
            for p in sorted(parts, key=len):
                if not any(p[:len(k)] == k for k in keep):
                    keep.append(p)
            self.include = keep

    def covers_file(self, rel: str) -> bool:
        """이 상대경로(파일)가 이 범위의 스캔 대상 영역 안에 있나."""
        parts = [nfc(x) for x in rel.split("/") if x]
        dirs = parts[:-1]
        if self.include is None:
            if not dirs:
                return True
            if dirs[0].startswith("_") and config.ROOT_UNDERSCORE_DEFAULT_OFF:
                return False
            return not any(is_excluded_dir(d) for d in dirs)
        for k in self.include:
            if dirs[:len(k)] == k and not any(is_excluded_dir(d) for d in dirs[len(k):]):
                return True
        return False


# ---------------------------------------------------------------- 순회


def _list_dir(root: str, dir_rel: str, warnings: list[str],
              unreadable: list[str] | None = None) -> tuple[list[FileEntry], list[str]]:
    """폴더 하나: (파일 엔트리들, 하위 폴더 이름들). 심볼릭 링크·무시 파일은 건너뜀."""
    path = os.path.join(root, dir_rel) if dir_rel else root
    files: list[FileEntry] = []
    subdirs: list[str] = []
    try:
        it = sorted(os.scandir(path), key=lambda e: e.name)
    except OSError as e:
        warnings.append(f"폴더를 읽지 못함: {dir_rel or '.'} ({e.strerror})")
        if unreadable is not None:
            unreadable.append(dir_rel)
        return files, subdirs
    for e in it:
        try:
            if e.is_symlink():
                continue
            if e.is_dir(follow_symlinks=False):
                subdirs.append(e.name)
            elif e.is_file(follow_symlinks=False):
                if is_ignored_file(e.name):
                    continue
                st = e.stat(follow_symlinks=False)
                _, ext = split_ext(e.name)
                rel = f"{dir_rel}/{e.name}" if dir_rel else e.name
                files.append(FileEntry(rel, e.name, st.st_size, st.st_mtime_ns, ext))
        except OSError as ex:
            warnings.append(f"읽지 못함: {e.name} ({ex.strerror})")
    return files, subdirs


def iter_folders(root: str, scope: Scope | None = None,
                 warnings: list[str] | None = None,
                 unreadable: list[str] | None = None) -> Iterator[tuple[str, list[FileEntry]]]:
    """범위 안 모든 폴더를 (상대경로, 파일 엔트리들)로 순회. 제외 규칙은 §5.3."""
    scope = scope or Scope(None)
    warnings = warnings if warnings is not None else []
    stack: list[str] = []
    if scope.include is None:
        stack.append("")
    else:
        for p in scope.include:
            rel = "/".join(p)
            if any(is_excluded_dir(x) for x in p):
                warnings.append(f"범위에서 제외되는 폴더라 건너뜀: {rel}")
                continue
            if not os.path.isdir(os.path.join(root, rel)):
                warnings.append(f"범위 폴더가 없음: {rel}")
                if unreadable is not None:
                    unreadable.append(rel)
                continue
            stack.append(rel)
    stack.reverse()
    while stack:
        d = stack.pop()
        files, subdirs = _list_dir(root, d, warnings, unreadable)
        yield d, files
        nxt = []
        for name in subdirs:
            if is_excluded_dir(name):
                continue
            if d == "" and scope.include is None and name.startswith("_") and config.ROOT_UNDERSCORE_DEFAULT_OFF:
                continue
            nxt.append(f"{d}/{name}" if d else name)
        stack.extend(reversed(nxt))


# ---------------------------------------------------------------- 동반 파일 묶기 (§5.4)

_EDIT_RE = re.compile(config.EDIT_STEM_RE, re.I)
_DUP_RE = re.compile(config.DUP_SUFFIX_RE)
_TIDY_RE = re.compile(config.TIDY_SUFFIX_RE)


def _kind_of(ext: str) -> str | None:
    if ext in config.PHOTO_EXTS:
        return "photo"
    if ext in config.VIDEO_EXTS:
        return "video"
    if ext in config.RAW_EXTS:
        return "raw"
    return None


def edit_base_stem(stem_name: str, known) -> str | None:
    """편집본 stem 이면 원본 stem 의 ckey(known 안에 있을 때만), 아니면 None.

    ` (tidy-N)` 접미는 떼고 패턴을 본다. 원본 후보는 같은 접미를 단 이름 → 접미 없는 이름 순
    (묶음은 통째로 접미사가 붙으므로 보통 둘 다 같은 접미).
    """
    return _edit_base_info(stem_name, known)[0]


def _edit_base_info(stem_name: str, known) -> tuple[str | None, bool]:
    """(원본 ckey | None, 편집본에만 ` (tidy-N)` 접미가 있어 접미 없는 원본으로 짝지었는지)."""
    core, suf = stem_name, ""
    t = _TIDY_RE.match(stem_name)
    if t:
        core, suf = t.group("core"), t.group("suf")
    m = _EDIT_RE.match(core)
    if not m:
        return None, False
    base = m.group("base") if m.group("base") is not None else m.group("head") + m.group("pre") + m.group("num")
    for cand in ((base + suf, base) if suf else (base,)):
        k = ckey(cand)
        if k in known and k != ckey(stem_name):
            return k, bool(suf) and cand == base
    return None, False


def _photo_rank(e: FileEntry) -> tuple[int, str]:
    order = config.PHOTO_REP_ORDER
    return (order.index(e.ext) if e.ext in order else len(order), e.name)


def build_groups(entries: list[FileEntry],
                 content_ids: dict[str, str] | None = None) -> tuple[list[Group], list[str]]:
    """한 폴더의 파일들을 대표 항목 + 동반 파일로 묶는다. 반환 (그룹들, 짝 없는 xmp/aae rel 들).

    content_ids: {rel_nfc: ContentIdentifier} — T2(meta)가 채운다. 둘 다 ID 가 있으면 ID 로만 짝짓고,
    없으면 같은 stem · 다른 짝 없음 · ` (1)` 접미 아님 일 때만 짝(§5.4). 값이 "" 이면 "메타를 읽었지만 ID 없음"
    — 한쪽만 ID 일 때 상대가 "" 면 짝 안 함, 상대가 맵에 아예 없으면(메타 미추출) stem 규칙(F12).
    """
    cids = content_ids or {}
    photos, videos, raws, xmps, aaes = [], [], [], [], []
    for e in entries:
        if e.ext == config.XMP_EXT:
            xmps.append(e)
        elif e.ext == config.AAE_EXT:
            aaes.append(e)
        else:
            k = _kind_of(e.ext)
            if k == "photo":
                photos.append(e)
            elif k == "video":
                videos.append(e)
            elif k == "raw":
                raws.append(e)

    stem = lambda e: ckey(split_ext(e.name)[0])           # noqa: E731
    cid = lambda e: cids.get(e.rel_nfc)                    # noqa: E731

    groups: list[Group] = []
    owner_by_name: dict[str, Group] = {}                   # ckey(파일명) -> 그룹
    stem_owner: dict[str, Group] = {}                      # ckey(stem) -> 그룹(aae · stem.xmp 용)

    def attach(g: Group, e: FileEntry, role: str) -> None:
        if any(x is e for x, _ in g.companions):
            return
        g.companions.append((e, role))
        owner_by_name[ckey(e.name)] = g

    # --- 사진 대표. IMG_E1234 편집본은 짝(IMG_1234) 이 있으면 동반
    by_stem: dict[str, list[FileEntry]] = {}
    for p in photos:
        by_stem.setdefault(stem(p), []).append(p)
    rep_of_stem = {s: sorted(v, key=_photo_rank)[0] for s, v in by_stem.items()}

    def edit_base(p: FileEntry) -> str | None:
        return edit_base_stem(split_ext(p.name)[0], rep_of_stem)

    photo_group: dict[int, Group] = {}                     # id(FileEntry) -> Group
    for p in sorted(photos, key=lambda e: e.name):
        if edit_base(p) is not None:
            continue
        g = Group(p, "photo")
        groups.append(g)
        photo_group[id(p)] = g
        owner_by_name[ckey(p.name)] = g
    for s, rep in rep_of_stem.items():
        if id(rep) in photo_group:
            stem_owner[s] = photo_group[id(rep)]
    # F11: 편집본에만 ` (tidy-N)` 접미가 붙은 것은 나중에 — 원본에 이미 다른 편집본이 딸려 있으면 짝짓지 않음(독립)
    suffix_only = lambda p: _edit_base_info(split_ext(p.name)[0], rep_of_stem)[1]   # noqa: E731
    for p in sorted(photos, key=lambda e: (suffix_only(e), e.name)):
        base = edit_base(p)
        if base is None:
            continue
        g = stem_owner.get(base)
        if g is not None and suffix_only(p) and any(r == "edit" for _, r in g.companions):
            g = None
        if g is None:                                      # 방어: 짝이 편집본이면(이론상 없음) 단독 · F11 위
            g = Group(p, "photo")
            groups.append(g)
            photo_group[id(p)] = g
            owner_by_name[ckey(p.name)] = g
            stem_owner[stem(p)] = g
            continue
        attach(g, p, "edit")
        stem_owner[stem(p)] = g                            # IMG_E1234.AAE 등

    # --- RAW: 같은 stem 사진이 있으면 동반, 없으면 단독
    for r in sorted(raws, key=lambda e: e.name):
        g = stem_owner.get(stem(r))
        if g is not None and g.kind == "photo":
            attach(g, r, "raw")
        else:
            g = Group(r, "raw")
            groups.append(g)
            owner_by_name[ckey(r.name)] = g
            stem_owner.setdefault(stem(r), g)

    # --- 동영상: 라이브 짝 또는 단독
    live_ok = [v for v in videos if v.ext in config.LIVE_VIDEO_EXTS]
    paired: set[int] = set()
    photos_by_cid: dict[str, list[FileEntry]] = {}
    for p in photos:
        if cid(p):
            photos_by_cid.setdefault(cid(p), []).append(p)
    # (1) ContentIdentifier 우선
    for v in sorted(live_ok, key=lambda e: e.name):
        c = cid(v)
        if not c:
            continue
        cands = photos_by_cid.get(c, [])
        if len(cands) == 1 and id(cands[0]) in photo_group:
            attach(photo_group[id(cands[0])], v, "live")
            paired.add(id(v))
    # (2) stem 규칙: 양쪽 다 ID 가 없을 때, 각각 유일, ` (n)` 접미 아님
    movs_by_stem: dict[str, list[FileEntry]] = {}
    for v in live_ok:
        movs_by_stem.setdefault(stem(v), []).append(v)
    for v in sorted(live_ok, key=lambda e: e.name):
        if id(v) in paired:
            continue
        s = stem(v)
        ps = by_stem.get(s, [])
        if len(ps) != 1 or len(movs_by_stem[s]) != 1:
            continue
        p = ps[0]
        if _DUP_RE.match(split_ext(v.name)[0]) or _DUP_RE.match(split_ext(p.name)[0]):
            continue
        cv, cp = cid(v), cid(p)
        if cv and cp:                                      # 둘 다 ID — 같아야 짝
            if cv != cp:
                continue
        elif cv or cp:                                     # 한쪽만 ID — 상대가 메타를 읽고도 ID 가 없으면 ID 로만,
            other = p if cv else v                         # 아직 메타를 안 읽었으면(맵에 없음) stem 규칙(F12)
            if other.rel_nfc in cids:
                continue
        g = photo_group.get(id(p))
        if g is None:
            g = stem_owner.get(s)
        if g is None:
            continue
        attach(g, v, "live")
        paired.add(id(v))
    for v in sorted(videos, key=lambda e: e.name):
        if id(v) in paired:
            continue
        g = Group(v, "video")
        groups.append(g)
        owner_by_name[ckey(v.name)] = g
        stem_owner.setdefault(stem(v), g)

    # --- 사이드카
    orphans: list[str] = []
    for x in sorted(xmps, key=lambda e: e.name):
        base = x.name[:-len(config.XMP_EXT)]
        g = owner_by_name.get(ckey(base))                  # IMG_1.HEIC.xmp
        placed = False
        if g is not None:
            attach(g, x, "xmp")
            placed = True
        else:
            g = stem_owner.get(ckey(base))                 # IMG_1.xmp
            if g is not None:
                attach(g, x, "xmp")
                placed = True
        if not placed:
            orphans.append(x.rel)
    for a in sorted(aaes, key=lambda e: e.name):
        g = stem_owner.get(stem(a))
        if g is None:
            orphans.append(a.rel)
        else:
            attach(g, a, "aae")

    groups.sort(key=lambda g: g.rep.name)
    return groups, orphans


def scan_tree(root: str, scope: Scope | list[str] | None = None,
              content_ids: dict[str, str] | None = None) -> TreeResult:
    """범위 전체를 나열해 그룹으로 묶는다 (DB 안 씀)."""
    if not isinstance(scope, Scope):
        scope = Scope(scope)
    warnings: list[str] = []
    groups: list[Group] = []
    orphans: list[str] = []
    unreadable: list[str] = []
    for _, files in iter_folders(root, scope, warnings, unreadable):
        g, o = build_groups(files, content_ids)
        groups.extend(g)
        orphans.extend(o)
    return TreeResult(groups, orphans, warnings, unreadable)


def _db_content_ids(c) -> dict[str, str]:
    """DB 에 저장된 ContentIdentifier -> {rel_nfc: id}. 라이브 동반 MOV 는 대표 항목의 ID 를 물려받는다
    (동반 파일은 자기 ID 칸이 없어서, 안 그러면 한쪽만 ID 가 있는 것으로 보여 짝이 풀린다).
    메타를 읽었는데 ID 가 없는 항목은 "" (build_groups 가 '메타 미추출' 과 구분, F12)."""
    out = {r["rel_nfc"]: r["content_id"] for r in c.execute(
        "SELECT rel_nfc, content_id FROM items WHERE content_id IS NOT NULL AND content_id != ''")}
    for r in c.execute(
            "SELECT k.rel_nfc, i.content_id FROM companions k JOIN items i ON i.id=k.item_id "
            "WHERE k.role='live' AND i.content_id IS NOT NULL AND i.content_id != ''"):
        out.setdefault(r["rel_nfc"], r["content_id"])
    for r in c.execute(
            "SELECT i.rel_nfc FROM items i JOIN steps s ON s.item_id=i.id AND s.step=? "
            "WHERE i.content_id IS NULL OR i.content_id = ''", (config.STEP_META,)):
        out.setdefault(r["rel_nfc"], "")
    return out


def _under(rel: str, folders: list[str]) -> bool:
    n = nfc(rel)
    for f in folders:
        f = nfc(f)
        if f == "" or n.startswith(f + "/"):
            return True
    return False


# ---------------------------------------------------------------- 지문


def qhash(path: str, size: int | None = None) -> str:
    """앞·뒤 64KB 의 blake2b(크기 포함). 작은 파일은 전체."""
    n = config.QHASH_BYTES
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        if size is None:
            size = os.fstat(f.fileno()).st_size
        h.update(str(size).encode())
        if size <= 2 * n:
            h.update(f.read())
        else:
            h.update(f.read(n))
            f.seek(size - n)
            h.update(f.read(n))
    return h.hexdigest()


# ---------------------------------------------------------------- DB 반영


def scan_into_db(db: TidyDB, root: str, scope: Scope | list[str] | None = None,
                 content_ids: dict[str, str] | None = None,
                 progress: Callable[[int, int], None] | None = None,
                 cancel: Callable[[], bool] | None = None) -> ScanSummary:
    """범위를 나열해 items/companions 를 갱신한다.

    - rel_nfc 같으면 (size, mtime) 으로 변경 판단, 안 바뀌면 qhash 재계산 안 함.
    - 범위 안에서 안 보이는 행은 gone=1.
    - 새로 보인 파일이 사라진 행과 (size, qhash) 가 **유일하게** 맞을 때만 이어 붙임(결정은 승계 안 함 §12.3, 확정 인물은 제안으로 내려 남김 F14).
      여럿이면 새 항목 + 경고.
    """
    if not isinstance(scope, Scope):
        scope = Scope(scope)
    if content_ids is None:
        content_ids = _db_content_ids(db.conn())
    tree = scan_tree(root, scope, content_ids)
    summary = ScanSummary(orphans=tree.orphans, warnings=list(tree.warnings))
    now = int(time.time())
    total = len(tree.groups)
    summary.total = total
    done = 0

    with db.batch() as b:
        c = db.conn()
        rows = {r["rel_nfc"]: r for r in c.execute(
            "SELECT id, rel, rel_nfc, size, mtime, qhash, gone, ext, kind FROM items")}
        rows_by_id = {r["id"]: r for r in rows.values()}
        cancelled = False
        seen_ids: set[int] = set()
        item_of_group: dict[int, int] = {}                 # id(Group) -> items.id
        new_groups: list[tuple[Group, str | None]] = []

        for g in tree.groups:
            if cancel and cancel():
                summary.warnings.append("취소됨, 일부만 반영")
                cancelled = True
                break
            rep = g.rep
            row = rows.get(rep.rel_nfc)
            if row is not None:
                seen_ids.add(row["id"])
                item_of_group[id(g)] = row["id"]
                same = (row["size"] == rep.size and row["mtime"] == rep.mtime)
                if same and row["qhash"]:
                    if row["gone"]:
                        summary.revived += 1
                    else:
                        summary.unchanged += 1
                    c.execute("UPDATE items SET rel=?, folder=?, gone=0, last_seen=?, ext=?, kind=? WHERE id=?",
                              (rep.rel, rep.folder, now, rep.ext, g.kind, row["id"]))
                else:
                    try:
                        qh = qhash(os.path.join(root, rep.rel), rep.size)
                    except OSError as e:
                        summary.warnings.append(f"읽지 못함: {rep.rel} ({e.strerror})")
                        continue
                    if row["gone"]:
                        summary.revived += 1
                    else:
                        summary.changed += 1
                    c.execute("UPDATE items SET rel=?, folder=?, size=?, mtime=?, qhash=?, ext=?, kind=?, "
                              "gone=0, last_seen=? WHERE id=?",
                              (rep.rel, rep.folder, rep.size, rep.mtime, qh, rep.ext, g.kind, now, row["id"]))
                    if not same:
                        c.execute("DELETE FROM steps WHERE item_id=?", (row["id"],))   # 다시 분석
            else:
                try:
                    qh = qhash(os.path.join(root, rep.rel), rep.size)
                except OSError as e:
                    summary.warnings.append(f"읽지 못함: {rep.rel} ({e.strerror})")
                    continue
                new_groups.append((g, qh))
            done += 1
            if progress and done % 50 == 0:
                progress(done, total)
            b.tick()

        # --- 사라진 행 후보 = 이번에 범위 안에서 안 보인 행 + 이미 gone 인 행
        moved_ids = {r[0] for r in c.execute(MOVED_DONE_IDS_SQL)}      # 숨김 판정과 같은 기준(F16)
        # 이동 도중(intent) 항목만 gone 표시 예외 — 끝나지 않은 이동은 reconcile 이 정리한다(F5).
        # 이동을 마친(done) 항목은 예전처럼 gone=1 — 사람 탭·counts 에서 빠지고, 되돌리기가 gone=0 으로 돌린다.
        intent_ids = {r[0] for r in c.execute("SELECT DISTINCT item_id FROM moves WHERE state='intent'")}
        gone_pool: dict[tuple[int, str], list[int]] = {}
        newly_gone: list[int] = []
        for r in ([] if cancelled else rows.values()):
            if r["id"] in seen_ids:
                continue
            if not r["gone"]:
                if not scope.covers_file(r["rel"]):
                    continue                                   # 이번 범위 밖 — 건드리지 않음
                if _under(r["rel"], tree.unreadable):
                    continue                                   # 폴더를 못 읽음 — 이번엔 판단 보류
                if r["id"] in intent_ids:
                    continue                                   # 이동 도중(intent) 항목 — gone 아님
                newly_gone.append(r["id"])
            if r["id"] in moved_ids:
                continue                                       # 이동해 둔 항목엔 새 파일을 붙이지 않음
            if r["qhash"]:
                gone_pool.setdefault((r["size"], r["qhash"]), []).append(r["id"])

        new_by_fp: dict[tuple[int, str], list[int]] = {}
        for i, (g, qh) in enumerate(new_groups):
            new_by_fp.setdefault((g.rep.size, qh), []).append(i)

        rejoin_gone_ids: set[int] = set()
        for i, (g, qh) in enumerate(new_groups):
            fp = (g.rep.size, qh)
            cands = gone_pool.get(fp, [])
            if not cands:
                continue
            if len(cands) == 1 and len(new_by_fp[fp]) == 1:
                old = rows_by_id[cands[0]]
                rep = g.rep
                c.execute("UPDATE items SET rel=?, rel_nfc=?, folder=?, size=?, mtime=?, qhash=?, ext=?, kind=?, "
                          "gone=0, last_seen=? WHERE id=?",
                          (rep.rel, rep.rel_nfc, rep.folder, rep.size, rep.mtime, qh, rep.ext, g.kind, now, old["id"]))
                # 결정은 이어받지 않는다. 얼굴은 남기되 확정 인물은 제안(source=carried)으로 내린다(F14) —
                # 폴더 이름만 바꿔도 붙인 이름이 사라지지 않게, 캡틴이 다시 "맞음"을 눌러 확정.
                c.execute("DELETE FROM decisions WHERE item_id=?", (old["id"],))
                c.execute("UPDATE faces SET state='suggested', source=?, cluster=NULL "
                          "WHERE item_id=? AND state='confirmed'", (config.FACE_SOURCE_CARRIED, old["id"]))
                c.execute("DELETE FROM reasons WHERE item_id=?", (old["id"],))
                summary.rejoined.append((old["rel"], rep.rel))
                item_of_group[id(g)] = old["id"]
                seen_ids.add(old["id"])
                rejoin_gone_ids.add(old["id"])
                new_groups[i] = (None, qh)                      # type: ignore[assignment]
            else:
                summary.warnings.append(
                    f"지문이 같은 사라진 항목이 여럿이라 이어 붙이지 않고 새 항목으로 둠: {g.rep.rel}")

        for g, qh in new_groups:
            if g is None:
                continue
            rep = g.rep
            cur = c.execute(
                "INSERT INTO items(rel, rel_nfc, folder, size, mtime, qhash, ext, kind, first_seen, last_seen) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (rep.rel, rep.rel_nfc, rep.folder, rep.size, rep.mtime, qh, rep.ext, g.kind, now, now))
            item_of_group[id(g)] = cur.lastrowid
            summary.new += 1
            b.tick()

        for iid in newly_gone:
            if iid not in rejoin_gone_ids:
                c.execute("UPDATE items SET gone=1 WHERE id=?", (iid,))
                summary.gone += 1

        # --- 동반 파일 갱신
        for g in tree.groups:
            iid = item_of_group.get(id(g))
            if iid is None:
                continue
            # F11: 예전엔 독립 항목이던 파일(편집본 등)이 이제 동반으로 흡수됨 — 그 항목에 결정이 있었으면
            # 대표의 '버림'을 미결정으로 되돌린다(편집본 '남김' 의도가 조용히 사라져 함께 옮겨지는 것 방지).
            absorbed = [rows[e.rel_nfc] for e, _ in g.companions
                        if e.rel_nfc in rows and rows[e.rel_nfc]["id"] != iid]
            decided = [a for a in absorbed if (c.execute(
                "SELECT state FROM decisions WHERE item_id=?", (a["id"],)).fetchone() or ["undecided"])[0]
                != "undecided"]
            if decided:
                d = c.execute("SELECT state FROM decisions WHERE item_id=?", (iid,)).fetchone()
                if d and d[0] == "drop":
                    c.execute("UPDATE decisions SET state='undecided', at=? WHERE item_id=?", (now, iid))
                    summary.warnings.append(
                        "따로 결정해 둔 파일(%s)이 %s 의 동반 파일로 묶여, '버림'을 미결정으로 되돌림 — 다시 확인하세요"
                        % (", ".join(a["rel"] for a in decided), g.rep.rel))
                # F12: 흡수된 옛 항목의 결정은 한 번만 반영 — 지워 두어 다음 스캔에서 대표 결정을 다시 바꾸지 않게
                c.executemany("DELETE FROM decisions WHERE item_id=?", [(a["id"],) for a in decided])
            c.execute("DELETE FROM companions WHERE item_id=?", (iid,))
            for e, role in g.companions:
                c.execute("INSERT OR REPLACE INTO companions(item_id, rel, rel_nfc, role, size, mtime) "
                          "VALUES(?,?,?,?,?,?)", (iid, e.rel, e.rel_nfc, role, e.size, e.mtime))
            c.execute("UPDATE items SET has_xmp=? WHERE id=?", (1 if g.has_xmp else 0, iid))
            b.tick()

    if progress:
        progress(total, total)
    return summary
