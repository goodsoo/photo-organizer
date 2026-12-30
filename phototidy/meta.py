"""메타 단계: exiftool `-stay_open` 배치로 촬영시각·크기·방향·Apple BurstUUID·ContentIdentifier 를 읽어 items 에 저장.

- exiftool 이 없으면 경고 + PIL EXIF 만(연사·라이브 ID 없음), 진행은 계속.
- xmp 동반 파일이 있으면 `xmp.read_xmp` 로 rating·xmp_ok 를 채운다(★5·파싱 실패 = 후보 제외, P2).
- content_id 는 items.content_id 에 저장한다(다음 스캔이 DB 에서 읽어 라이브 짝을 맺음).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from typing import Callable, Iterable

from . import config, xmp
from .common import (abs_path, cancelled, ensure_tables, mark_gone, mark_step, pending_items)

_DT_RE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")


def find_exiftool() -> str | None:
    return shutil.which("exiftool") or next(
        (p for p in ("/opt/homebrew/bin/exiftool", "/usr/local/bin/exiftool") if os.path.exists(p)), None)


class ExifTool:
    """`exiftool -stay_open True -@ -` 상주 프로세스."""

    def __init__(self, exe: str):
        self.p = subprocess.Popen([exe, "-stay_open", "True", "-@", "-"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self, paths: list[str]) -> list[dict]:
        args = ["-j", "-n", "-charset", "filename=utf8"] + [f"-{t}" for t in config.EXIF_TAGS] + list(paths)
        self.p.stdin.write(("\n".join(args) + "\n-execute\n").encode("utf-8"))
        self.p.stdin.flush()
        buf = b""
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("exiftool 이 응답 없이 종료됨")
            if line.strip() == b"{ready}":
                break
            buf += line
        buf = buf.strip()
        if not buf:
            return []
        return json.loads(buf.decode("utf-8", "replace"))

    def close(self) -> None:
        try:
            self.p.stdin.write(b"-stay_open\nFalse\n")
            self.p.stdin.flush()
            self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:                                   # noqa: BLE001
            self.p.kill()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def parse_taken(s, offset=None) -> str | None:
    """EXIF 'YYYY:MM:DD HH:MM:SS[.ss][+09:00]' -> 'YYYY-MM-DDTHH:MM:SS[+09:00]'. 0000 날짜·형식 불량은 None."""
    if not s or not isinstance(s, str):
        return None
    m = _DT_RE.match(s)
    if not m:
        return None
    y, mo, d, h, mi, se = (int(x) for x in m.groups())
    try:
        datetime(y, mo, d, h, mi, se)
    except ValueError:
        return None
    out = f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{se:02d}"
    tail = s[m.end():]
    off = offset if isinstance(offset, str) and re.match(r"^[+-]\d{2}:\d{2}$", offset) else None
    if off is None:
        mm = re.search(r"([+-]\d{2}:\d{2}|Z)$", tail)
        off = mm.group(1) if mm else None
    return out + (off if off and off != "Z" else "")


def taken_naive(s: str | None) -> datetime | None:
    """저장된 taken_at 에서 시각만(오프셋 무시) 파싱 — 같은 폴더 안 비교용."""
    if not s:
        return None
    try:
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _from_exiftool(d: dict) -> dict:
    taken = (parse_taken(d.get("DateTimeOriginal"), d.get("OffsetTimeOriginal"))
             or parse_taken(d.get("CreateDate"), d.get("OffsetTime")))

    def num(k):
        v = d.get(k)
        return int(v) if isinstance(v, (int, float)) else None

    gps = d.get("GPSLatitude") is not None and d.get("GPSLongitude") is not None
    return {
        "taken_at": taken, "w": num("ImageWidth"), "h": num("ImageHeight"),
        "orientation": num("Orientation"),
        "burst_id": str(d["BurstUUID"]) if d.get("BurstUUID") else None,
        "content_id": str(d["ContentIdentifier"]) if d.get("ContentIdentifier") else None,
        "make": str(d["Make"]).strip() if d.get("Make") else None,
        "model": str(d["Model"]).strip() if d.get("Model") else None,
        "has_gps": 1 if gps else 0,
    }


def _from_pil(path: str) -> dict:
    out = {"taken_at": None, "w": None, "h": None, "orientation": None, "burst_id": None,
           "content_id": None, "make": None, "model": None, "has_gps": 0}
    try:
        from PIL import Image
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:                                   # noqa: BLE001
            pass
        with Image.open(path) as im:
            out["w"], out["h"] = im.size
            ex = im.getexif()
            out["orientation"] = ex.get(0x0112)
            out["make"] = (ex.get(0x010F) or None) and str(ex.get(0x010F)).strip()
            out["model"] = (ex.get(0x0110) or None) and str(ex.get(0x0110)).strip()
            sub = ex.get_ifd(0x8769)
            out["taken_at"] = parse_taken(sub.get(0x9003) or sub.get(0x9004) or ex.get(0x0132),
                                          sub.get(0x9011))
            out["has_gps"] = 1 if ex.get_ifd(0x8825) else 0
    except Exception:                                       # noqa: BLE001 — 읽기 실패해도 진행
        pass
    return out


def xmp_state(db, root, item_id: int) -> tuple[int | None, int | None]:
    """동반 xmp 들에서 (rating, xmp_ok). xmp 가 없으면 (None, None). 하나라도 파싱 실패면 xmp_ok=0."""
    rows = db.conn().execute("SELECT rel FROM companions WHERE item_id=? AND role='xmp'", (item_id,)).fetchall()
    if not rows:
        return None, None
    rating, ok = None, 1
    for r in rows:
        info = xmp.read_xmp(abs_path(root, r["rel"]))
        if info is None:
            continue
        if not info.ok:
            ok = 0
            continue
        if info.rating is not None:
            rating = info.rating if rating is None else max(rating, info.rating)
    return rating, ok


def run_meta(db, root, item_ids: Iterable[int] | None = None,
             progress: Callable[[int, int], None] | None = None, cancel=None) -> dict:
    """메타 단계. item_ids=None 이면 meta 가 안 끝난 전부. 반환 {done, gone, warnings, exiftool}."""
    ensure_tables(db)
    rows = pending_items(db, config.STEP_META, item_ids)
    summary = {"done": 0, "gone": 0, "warnings": [], "exiftool": False}
    total = len(rows)
    if not total:
        return summary
    exe = find_exiftool()
    et: ExifTool | None = None
    if exe:
        try:
            et = ExifTool(exe)
            summary["exiftool"] = True
        except OSError as e:
            summary["warnings"].append(f"exiftool 실행 실패({e}), PIL EXIF 만 사용")
    else:
        summary["warnings"].append("exiftool 이 없어 PIL EXIF 만 읽습니다(연사·라이브 짝 정보 없음)")
    try:
        n = 0
        with db.batch() as b:
            c = db.conn()
            for i in range(0, total, config.EXIFTOOL_BATCH):
                if cancelled(cancel):
                    summary["warnings"].append("취소됨, 일부만 반영")
                    break
                chunk = rows[i:i + config.EXIFTOOL_BATCH]
                live = []
                for r in chunk:
                    if os.path.exists(abs_path(root, r["rel"])):
                        live.append(r)
                    else:
                        c.execute("UPDATE items SET gone=1 WHERE id=?", (r["id"],))
                        summary["gone"] += 1
                by_path: dict[str, dict] = {}
                if et and live:
                    try:
                        for d in et.read([abs_path(root, r["rel"]) for r in live]):
                            by_path[d.get("SourceFile")] = d
                    except Exception as e:                  # noqa: BLE001
                        summary["warnings"].append(f"exiftool 배치 실패({e}), 이 묶음은 PIL 로 대체")
                        et.close()
                        et = None
                for r in live:
                    p = abs_path(root, r["rel"])
                    d = by_path.get(p)
                    m = _from_exiftool(d) if d is not None else _from_pil(p)
                    rating, xok = xmp_state(db, root, r["id"])
                    c.execute(
                        "UPDATE items SET taken_at=?, w=?, h=?, orientation=?, burst_id=?, content_id=?, "
                        "rating=?, xmp_ok=? WHERE id=?",
                        (m["taken_at"], m["w"], m["h"], m["orientation"], m["burst_id"], m["content_id"],
                         rating, xok, r["id"]))
                    c.execute("INSERT INTO item_meta(item_id, make, model, has_gps) VALUES(?,?,?,?) "
                              "ON CONFLICT(item_id) DO UPDATE SET make=excluded.make, model=excluded.model, "
                              "has_gps=excluded.has_gps", (r["id"], m["make"], m["model"], m["has_gps"]))
                    mark_step(c, r["id"], config.STEP_META)
                    summary["done"] += 1
                    b.tick()
                n += len(chunk)
                if progress:
                    progress(n, total)
    finally:
        if et:
            et.close()
    return summary


def content_id_map(db) -> dict[str, str]:
    """{rel_nfc: ContentIdentifier} — scan.scan_tree/scan_into_db(content_ids=...) 에 넘겨 라이브 짝을 다시 맺는다.
    F12: scan._db_content_ids 와 같은 규칙(라이브 동반 MOV 는 대표의 ID 를 물려받음, 메타 읽고 ID 없음 = "").
    따로 두면 동반 MOV 가 ID 없이 보여 두 번째 분석부터 라이브 짝이 풀렸다."""
    from .scan import _db_content_ids
    return _db_content_ids(db.conn())
