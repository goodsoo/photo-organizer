"""Claude 판단 경로 (명세 §7, P7, §12.7): 컨택트 시트 export · 판정 import.

export: 경계 항목(스크린샷 라벨 0.3~0.8 · 흐림 10~30 · 어두움 경계, 결정 없음, gone/moved 아님)을
        `_organizer/judge/<batch>/sheet-NN.jpg`(4x4, 칸 번호) + manifest.json + INSTRUCTIONS.md 로.
import: verdicts.json 을 스키마·매니페스트·qhash 로 검증해 `judgments` 저장, junk -> reasons 'claude'.
        keep 은 결정을 바꾸지 않는다(자동 결정 없음). 앱엔 전송 버튼이 없고 시트는 사용자가 확인한 뒤 스킬이 읽는다.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import config
from .candidates import _scope, is_protected
from .common import ensure_tables
from .db import MOVED_IDS_SQL
from .thumbs import thumb_path

_BATCH_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_REASONS = ("screenshot", "blurry", "dark")

INSTRUCTIONS = """# 시트 판정 안내

각 `sheet-NN.jpg` 는 4x4 칸이고 칸 왼쪽 위의 큰 번호(1~16)가 `n` 입니다. 칸마다 사진 한 장을 보고 판정하세요.

## 판정 기준
- `junk`: 지워도 되는 것, 스크린샷·문서·영수증·밈·실수로 찍힌 것·심하게 흐리거나 너무 어두워 쓸 수 없는 것·중복.
- `keep`: 사람·장소·추억이 담겼거나 조금 흐려도 남길 가치가 있는 것.
- `unsure`: 모르겠으면 이쪽. (지우자는 제안은 사용자가 최종 결정합니다.)
- `reason`: screenshot | document | receipt | meme | accidental | blurry | dark | duplicate | other
- `note`: 한 줄(200자 이내). 사진의 일반적 종류만 적습니다.

## 지킬 것
- 사람의 이름·신원을 판정하거나 추측하지 마세요(요청하지도 않습니다).
- 신분증·여권·카드·계좌·주소 등 민감한 내용이 보여도 판정(`junk`/`keep`/`unsure`)만 하고, 그 내용(번호·이름·숫자)을 note 나 응답에 옮겨 적지 마세요.
- 칸에 없는 번호를 만들지 마세요. 시트에 보이는 칸만 판정합니다.

## 출력 형식 (JSON 배열, `verdicts.json`)
```json
[{"sheet": 1, "n": 3, "verdict": "junk", "reason": "screenshot", "note": "앱 화면"}]
```
- `sheet`: 시트 번호(sheet-01 → 1), `n`: 칸 번호 1~16.
- 저장 후 `python -m phototidy judge-import --root <루트> --batch <batch> --file verdicts.json`
"""


def judge_dir(root, batch: str) -> Path:
    return Path(root) / config.ORGANIZER_DIRNAME / "judge" / batch


def _root_of(db) -> Path:
    return db.path.parent.parent


def _targets(db, root, scope, reasons, limit) -> list[dict]:
    """대상 항목: [{item_id, qhash, rel, why}] (id 순)."""
    sc = _scope(scope)
    want = set(reasons) if reasons else set(_REASONS)
    q = ("SELECT i.id, i.rel, i.qhash, i.rating, i.xmp_ok, i.kind, q.blur, q.bright, q.dark_clip, "
         "COALESCE(d.state,'undecided') AS ds FROM items i LEFT JOIN quality q ON q.item_id=i.id "
         "LEFT JOIN decisions d ON d.item_id=i.id WHERE i.gone=0 AND i.kind='photo' AND "
         "i.id NOT IN (" + MOVED_IDS_SQL + ") ORDER BY i.id")       # 숨김 판정과 같은 기준(F16)
    rs: dict[int, dict[str, float]] = {}
    for r in db.conn().execute("SELECT item_id, reason, score FROM reasons"):
        rs.setdefault(r["item_id"], {})[r["reason"]] = r["score"]
    lo_s, hi_s = config.JUDGE_SCREENSHOT_RANGE
    lo_b, hi_b = config.JUDGE_BLUR_RANGE
    lo_d, hi_d = config.JUDGE_DARK_BORDER_BRIGHT
    out = []
    for r in db.conn().execute(q):
        if r["ds"] != "undecided" or is_protected(r) or not sc.covers_file(r["rel"]) or not r["qhash"]:
            continue
        mine = rs.get(r["id"], {})
        why = []
        s = mine.get("screenshot")
        if "screenshot" in want and s is not None and lo_s <= s < hi_s:
            why.append("screenshot")
        if "blurry" in want and r["blur"] is not None and lo_b <= r["blur"] <= hi_b \
                and r["bright"] is not None and r["bright"] >= config.BLUR_MIN_BRIGHT:
            why.append("blurry")
        if "dark" in want:
            d = mine.get("dark")
            border = d is not None and d < config.JUDGE_DARK_REASON_SCORE_MAX
            if not border and d is None and r["bright"] is not None and r["dark_clip"] is not None:
                border = lo_d <= r["bright"] < hi_d and r["dark_clip"] > config.JUDGE_DARK_BORDER_CLIP_MIN
            if border:
                why.append("dark")
        if why and thumb_path(root, r["id"]).is_file():
            out.append({"item_id": r["id"], "qhash": r["qhash"], "rel": r["rel"], "why": why})
    return out[:limit] if limit else out


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except Exception:                                           # noqa: BLE001
        return ImageFont.load_default()


def _render_sheet(root, cells: list[dict]) -> Image.Image:
    cols, rows = config.JUDGE_SHEET_COLS, config.JUDGE_SHEET_ROWS
    edge, pad = config.JUDGE_CELL_EDGE, config.JUDGE_CELL_PAD
    cell = edge + 2 * pad
    sheet = Image.new("RGB", (cols * cell, rows * cell), (255, 255, 255))
    d = ImageDraw.Draw(sheet)
    font = _font(64)
    for c in cells:
        k = c["n"] - 1
        x0, y0 = (k % cols) * cell, (k // cols) * cell
        d.rectangle([x0 + 2, y0 + 2, x0 + cell - 3, y0 + cell - 3], outline=(200, 200, 200))
        try:
            with Image.open(thumb_path(root, c["item_id"])) as im:
                im.load()
                im = im.convert("RGB")
                im.thumbnail((edge, edge))
        except Exception:                                       # noqa: BLE001
            im = Image.new("RGB", (edge, edge), (230, 230, 230))
        sheet.paste(im, (x0 + pad + (edge - im.width) // 2, y0 + pad + (edge - im.height) // 2))
        label = str(c["n"])
        box = d.textbbox((0, 0), label, font=font)
        w, h = box[2] - box[0], box[3] - box[1]
        d.rectangle([x0 + pad, y0 + pad, x0 + pad + w + 20, y0 + pad + h + 16], fill=(255, 255, 255))
        d.text((x0 + pad + 10 - box[0], y0 + pad + 8 - box[1]), label, fill=(210, 0, 0), font=font)
    return sheet


def export(db, root, scope, reasons=None, limit=None) -> dict:
    """-> {batch, dir, count, sheets}. 대상이 없으면 count 0, 폴더 안 만듦."""
    ensure_tables(db)
    root = Path(root)
    targets = _targets(db, root, scope, reasons, limit)
    per = config.JUDGE_SHEET_COLS * config.JUDGE_SHEET_ROWS
    batch = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = judge_dir(root, batch)
    if not targets:
        return {"batch": batch, "dir": str(out), "count": 0, "sheets": 0}
    n_sheets = (len(targets) + per - 1) // per
    n = 0
    while out.exists():                                         # 같은 초 재실행
        n += 1
        batch = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{n}"
        out = judge_dir(root, batch)
    out.mkdir(parents=True)
    sheets = []
    for si in range(n_sheets):
        chunk = targets[si * per:(si + 1) * per]
        cells = [{"n": k + 1, "item_id": t["item_id"], "qhash": t["qhash"], "rel": t["rel"]}
                 for k, t in enumerate(chunk)]
        img = _render_sheet(root, cells)
        dst = out / f"sheet-{si + 1:02d}.jpg"
        img.save(dst, format="JPEG", quality=config.THUMB_JPEG_QUALITY)
        sheets.append({"sheet": si + 1, "file": dst.name, "cells": cells})
    manifest = {"batch": batch, "created": int(time.time()), "sheets": sheets}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
    (out / "INSTRUCTIONS.md").write_text(INSTRUCTIONS, "utf-8")
    return {"batch": batch, "dir": str(out), "count": len(targets), "sheets": n_sheets}


# ---------------------------------------------------------------- import


def _check(v, idx: int):
    """-> (None, why) 또는 (정규화 dict, None)."""
    if not isinstance(v, dict):
        return None, "항목이 객체가 아님"
    sheet, n = v.get("sheet"), v.get("n")
    if isinstance(sheet, bool) or not isinstance(sheet, int) or isinstance(n, bool) or not isinstance(n, int):
        return None, "sheet/n 은 정수여야 함"
    if v.get("verdict") not in config.JUDGE_VERDICTS:
        return None, "verdict 는 keep|junk|unsure"
    if v.get("reason") not in config.JUDGE_REASONS:
        return None, "reason 값이 목록에 없음"
    note = v.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str):
        return None, "note 는 문자열"
    return {"sheet": sheet, "n": n, "verdict": v["verdict"], "reason": v["reason"],
            "note": note[:config.JUDGE_NOTE_MAX]}, None


def import_verdicts(db, root, batch: str, verdicts_path) -> dict:
    """-> {accepted, rejected:[{sheet,n,why}]}. 파일·매니페스트 자체가 잘못이면 ValueError."""
    ensure_tables(db)
    if not isinstance(batch, str) or not _BATCH_RE.match(batch):
        raise ValueError(f"batch 이름이 올바르지 않음: {batch!r}")
    mpath = judge_dir(root, batch) / "manifest.json"
    if not mpath.is_file():
        raise ValueError(f"매니페스트가 없음: {mpath}")
    try:
        manifest = json.loads(mpath.read_text("utf-8"))
        cells = {(s["sheet"], c["n"]): c for s in manifest["sheets"] for c in s["cells"]}
        for c in cells.values():
            c["item_id"], c["qhash"]                            # 필수 키 확인
    except (OSError, ValueError) as e:
        raise ValueError(f"매니페스트를 읽을 수 없음(JSON 오류): {mpath}, {e}") from None
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"매니페스트 형식이 잘못됨(키 누락 {e}): {mpath}") from None
    try:
        data = json.loads(Path(verdicts_path).read_text("utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"verdicts 파일을 읽을 수 없음: {e}") from e
    if not isinstance(data, list):
        raise ValueError("verdicts 는 JSON 배열이어야 함")
    accepted, rejected, seen = 0, [], set()
    now = int(time.time())
    with db.transaction() as c:
        for idx, raw in enumerate(data):
            v, why = _check(raw, idx)
            sh = raw.get("sheet") if isinstance(raw, dict) else None
            nn = raw.get("n") if isinstance(raw, dict) else None
            if why:
                rejected.append({"sheet": sh, "n": nn, "why": why})
                continue
            key = (v["sheet"], v["n"])
            cell = cells.get(key)
            if cell is None:
                rejected.append({"sheet": v["sheet"], "n": v["n"], "why": "매니페스트에 없는 시트/칸"})
                continue
            if key in seen:
                rejected.append({"sheet": v["sheet"], "n": v["n"], "why": "같은 칸이 중복"})
                continue
            seen.add(key)
            row = c.execute("SELECT qhash, gone FROM items WHERE id=?", (cell["item_id"],)).fetchone()
            if row is None or row["gone"]:
                rejected.append({"sheet": v["sheet"], "n": v["n"], "why": "항목이 사라졌거나 옮겨짐"})
                continue
            if row["qhash"] != cell["qhash"]:
                rejected.append({"sheet": v["sheet"], "n": v["n"], "why": "파일이 export 이후 바뀜(qhash 불일치)"})
                continue
            moved = c.execute("SELECT 1 FROM (" + MOVED_IDS_SQL + ") WHERE item_id=?", (cell["item_id"],)).fetchone()
            if moved:
                rejected.append({"sheet": v["sheet"], "n": v["n"], "why": "항목이 사라졌거나 옮겨짐"})
                continue
            iid = cell["item_id"]
            c.execute("DELETE FROM judgments WHERE item_id=? AND batch=?", (iid, batch))
            c.execute("INSERT INTO judgments(item_id, verdict, reason, note, batch, at) VALUES(?,?,?,?,?,?)",
                      (iid, v["verdict"], v["reason"], v["note"], batch, now))
            c.execute("DELETE FROM reasons WHERE item_id=? AND reason='claude'", (iid,))   # 새 판정이 이전 판정을 대체
            if v["verdict"] == "junk":
                det = {"verdict": "junk", "why": v["reason"], "note": v["note"], "batch": batch}
                c.execute("INSERT INTO reasons(item_id, reason, score, detail) VALUES(?,?,?,?)",
                          (iid, "claude", config.JUDGE_SCORE_JUNK, json.dumps(det, ensure_ascii=False)))
            accepted += 1
    return {"accepted": accepted, "rejected": rejected}
