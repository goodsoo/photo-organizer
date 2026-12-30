import json
import os

import pytest
from PIL import Image

from phototidy import claude_judge, config
from phototidy.__main__ import main
from tests.t2util import base_image, blurred, item_id, pipeline, save


def force_borderline(db, rels, blur=20.0):
    """합성으로 흐림 수치를 경계(10~30)로 고정하고 이유를 다시 만든다."""
    from phototidy import candidates
    for r in rels:
        db.conn().execute("UPDATE quality SET blur=?, bright=120 WHERE item_id=?", (blur, item_id(db, r)))
    db.conn().commit()
    candidates.rebuild_groups_and_reasons(db, ["2025"])


@pytest.fixture
def setup(db, root):
    rels = []
    for i in range(18):
        save(base_image(100 + i), root / "2025" / f"p{i:02d}.jpg")
        rels.append(f"2025/p{i:02d}.jpg")
    save(base_image(5), root / "2025" / "sharp.jpg")
    pipeline(db, root, ["2025"])
    force_borderline(db, rels)
    return rels


def test_export_sheets_numbers_manifest(db, root, setup):
    r = claude_judge.export(db, root, ["2025"])
    assert r["count"] == 18 and r["sheets"] == 2
    d = root / "_organizer" / "judge" / r["batch"]
    assert (d / "sheet-01.jpg").is_file() and (d / "sheet-02.jpg").is_file()
    assert (d / "INSTRUCTIONS.md").is_file()
    m = json.loads((d / "manifest.json").read_text("utf-8"))
    assert m["batch"] == r["batch"] and len(m["sheets"]) == 2
    assert [len(s["cells"]) for s in m["sheets"]] == [16, 2]
    assert [c["n"] for c in m["sheets"][0]["cells"]] == list(range(1, 17))
    assert [c["n"] for c in m["sheets"][1]["cells"]] == [1, 2]
    cell = m["sheets"][0]["cells"][0]
    assert set(cell) == {"n", "item_id", "qhash", "rel"} and cell["qhash"]
    side = 4 * (config.JUDGE_CELL_EDGE + 2 * config.JUDGE_CELL_PAD)
    with Image.open(d / "sheet-01.jpg") as im:
        assert im.size == (side, side)
        assert sum(im.getpixel((side - 1, side - 1))) > 740      # 흰 바탕
    txt = (d / "INSTRUCTIONS.md").read_text("utf-8")
    assert "verdict" in txt and "옮겨 적지" in txt


def test_export_excludes_decided_protected_sharp_and_limit(db, root, setup):
    db.set_decision(item_id(db, setup[0]), "keep")
    db.set_decision(item_id(db, setup[1]), "drop")
    r = claude_judge.export(db, root, ["2025"])
    assert r["count"] == 16 and r["sheets"] == 1
    r2 = claude_judge.export(db, root, ["2025"], limit=5)
    assert r2["count"] == 5
    assert claude_judge.export(db, root, ["2025"], reasons=["dark"])["count"] == 0
    # 범위 밖
    assert claude_judge.export(db, root, ["2024"])["count"] == 0


def _manifest(root, batch):
    return json.loads((root / "_organizer" / "judge" / batch / "manifest.json").read_text("utf-8"))


def _write(tmp_path, obj):
    p = tmp_path / "v.json"
    p.write_text(json.dumps(obj, ensure_ascii=False), "utf-8")
    return p


def v(sheet, n, verdict="junk", reason="blurry", note="x"):
    return {"sheet": sheet, "n": n, "verdict": verdict, "reason": reason, "note": note}


def test_import_ok_junk_unsure_keep_no_auto_decision(db, root, setup, tmp_path):
    r = claude_judge.export(db, root, ["2025"])
    m = _manifest(root, r["batch"])
    ids = {c["n"]: c["item_id"] for c in m["sheets"][0]["cells"]}
    res = claude_judge.import_verdicts(db, root, r["batch"], _write(tmp_path, [
        v(1, 1, "junk"), v(1, 2, "unsure"), v(1, 3, "keep", "other")]))
    assert res == {"accepted": 3, "rejected": []}
    c = db.conn()
    assert c.execute("SELECT COUNT(*) FROM judgments").fetchone()[0] == 3
    cl = {x["item_id"]: x for x in c.execute("SELECT * FROM reasons WHERE reason='claude'")}
    assert set(cl) == {ids[1]} and cl[ids[1]]["score"] == config.JUDGE_SCORE_JUNK
    assert json.loads(cl[ids[1]]["detail"])["why"] == "blurry"
    for n in (1, 2, 3):
        assert db.get_decision(ids[n]) == "undecided"
    # 재판정: junk -> keep 이면 claude 이유가 사라진다
    claude_judge.import_verdicts(db, root, r["batch"], _write(tmp_path, [v(1, 1, "keep", "other")]))
    assert c.execute("SELECT COUNT(*) FROM reasons WHERE reason='claude'").fetchone()[0] == 0


def test_import_survives_rebuild(db, root, setup, tmp_path):
    from phototidy import candidates
    r = claude_judge.export(db, root, ["2025"])
    claude_judge.import_verdicts(db, root, r["batch"], _write(tmp_path, [v(1, 1)]))
    candidates.rebuild_groups_and_reasons(db, ["2025"])
    assert db.conn().execute("SELECT COUNT(*) FROM reasons WHERE reason='claude'").fetchone()[0] == 1


def test_import_rejects_bad_items(db, root, setup, tmp_path):
    r = claude_judge.export(db, root, ["2025"])
    bad = [v(1, 1, verdict="maybe"), v(1, 2, reason="nope"), v(1, "3"), "str",
           v(9, 1), v(2, 3), v(1, 17), v(1, 4), v(1, 4)]
    res = claude_judge.import_verdicts(db, root, r["batch"], _write(tmp_path, bad))
    assert res["accepted"] == 1
    assert len(res["rejected"]) == 8
    whys = " ".join(x["why"] for x in res["rejected"])
    assert "verdict" in whys and "reason" in whys and "정수" in whys and "중복" in whys and "매니페스트" in whys


def test_import_rejects_qhash_mismatch(db, root, setup, tmp_path):
    r = claude_judge.export(db, root, ["2025"])
    m = _manifest(root, r["batch"])
    iid = m["sheets"][0]["cells"][0]["item_id"]
    db.conn().execute("UPDATE items SET qhash='changed' WHERE id=?", (iid,))
    db.conn().commit()
    res = claude_judge.import_verdicts(db, root, r["batch"], _write(tmp_path, [v(1, 1), v(1, 2)]))
    assert res["accepted"] == 1
    assert res["rejected"][0]["n"] == 1 and "qhash" in res["rejected"][0]["why"]
    assert db.conn().execute("SELECT COUNT(*) FROM reasons WHERE reason='claude'").fetchone()[0] == 1


def test_import_file_level_errors(db, root, setup, tmp_path):
    r = claude_judge.export(db, root, ["2025"])
    with pytest.raises(ValueError):
        claude_judge.import_verdicts(db, root, r["batch"], _write(tmp_path, {"a": 1}))
    with pytest.raises(ValueError):
        claude_judge.import_verdicts(db, root, "nobatch", _write(tmp_path, []))
    with pytest.raises(ValueError):
        claude_judge.import_verdicts(db, root, "../x", _write(tmp_path, []))
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", "utf-8")
    with pytest.raises(ValueError):
        claude_judge.import_verdicts(db, root, r["batch"], bad)


def test_cli_export_import(db, root, setup, tmp_path, capsys):
    db.close()                        # CLI 가 자기 연결을 연다
    assert main(["judge-export", "--root", str(root), "--scope", "2025", "--limit", "3"]) == 0
    out = capsys.readouterr().out
    assert "대상 3장" in out and "시트 1장" in out
    batch = out.split("batch ")[1].split()[0]
    f = _write(tmp_path, [v(1, 1), v(1, 99)])
    assert main(["judge-import", "--root", str(root), "--batch", batch, "--file", str(f)]) == 0
    out = capsys.readouterr()
    assert "반영 1건 · 거부 1건" in out.out


# ---------------------------------------------------------------- F4 리뷰 후속


def test_cli_export_refuses_other_host_lock(db, root, setup, capsys):
    db.close()
    lock = root / "_organizer" / config.LOCK_FILENAME
    lock.write_text(json.dumps({"pid": 1, "host": "other-mac.local", "time": 1}), "utf-8")
    assert main(["judge-export", "--root", str(root), "--scope", "2025"]) == 1
    err = capsys.readouterr().err
    assert "다른 맥" in err and "other-mac.local" in err
    assert not (root / "_organizer" / "judge").exists()
    assert json.loads(lock.read_text("utf-8"))["host"] == "other-mac.local"     # 남의 LOCK 은 그대로
    lock.unlink()
    assert main(["judge-export", "--root", str(root), "--scope", "2025"]) == 0
    assert not lock.exists()                                                 # 끝나면 LOCK 해제


def test_import_broken_manifest_is_value_error(db, root, setup, tmp_path, capsys):
    r = claude_judge.export(db, root, ["2025"])
    mp = root / "_organizer" / "judge" / r["batch"] / "manifest.json"
    f = _write(tmp_path, [v(1, 1)])
    mp.write_text("{broken", "utf-8")
    with pytest.raises(ValueError, match="매니페스트"):
        claude_judge.import_verdicts(db, root, r["batch"], f)
    mp.write_text(json.dumps({"batch": r["batch"]}), "utf-8")                # sheets 키 없음
    with pytest.raises(ValueError, match="키 누락"):
        claude_judge.import_verdicts(db, root, r["batch"], f)
    mp.write_text(json.dumps({"sheets": [{"sheet": 1, "cells": [{"n": 1}]}]}), "utf-8")   # item_id 없음
    with pytest.raises(ValueError, match="키 누락"):
        claude_judge.import_verdicts(db, root, r["batch"], f)
    db.close()
    assert main(["judge-import", "--root", str(root), "--batch", r["batch"], "--file", str(f)]) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("중단: 매니페스트")


# ---------------------------------------------------------------- F5 리뷰 후속


def test_cli_runs_alongside_local_serve_lock(db, root, setup, tmp_path, capsys):
    """같은 맥의 살아 있는 serve 가 LOCK 을 잡고 있어도 export/import 는 진행, LOCK 은 그대로(F5)."""
    import socket
    import subprocess
    import sys as _sys
    p = subprocess.Popen([_sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        lock = root / "_organizer" / config.LOCK_FILENAME
        body = json.dumps({"pid": p.pid, "host": socket.gethostname(), "time": 1})
        lock.write_text(body, "utf-8")
        assert main(["judge-export", "--root", str(root), "--scope", "2025"]) == 0
        out = capsys.readouterr().out
        batch = out.split("batch ")[1].split()[0]
        assert lock.read_text("utf-8") == body                                # serve 의 LOCK 은 그대로
        f = _write(tmp_path, [v(1, 1)])
        assert main(["judge-import", "--root", str(root), "--batch", batch, "--file", str(f)]) == 0
        assert "반영 1건" in capsys.readouterr().out
        assert lock.read_text("utf-8") == body
    finally:
        p.kill()
        p.wait()


def test_cli_still_refuses_other_host_lock_alive(db, root, setup, capsys):
    lock = root / "_organizer" / config.LOCK_FILENAME
    lock.write_text(json.dumps({"pid": os.getpid(), "host": "other-mac.local", "time": 1}), "utf-8")
    assert main(["judge-export", "--root", str(root), "--scope", "2025"]) == 1
    assert "다른 맥" in capsys.readouterr().err
