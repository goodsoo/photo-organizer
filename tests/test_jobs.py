"""T6 jobs: 폴더 단위 파이프라인 · 이어하기(steps) · 취소 · 사라진 파일 → gone."""
from __future__ import annotations

import pytest

from phototidy import config, jobs
from phototidy.jobs import JobRunner, folders_in_scope
from phototidy.scan import Scope
from tests.t2util import base_image, blurred, save


def build(root):
    for k in range(3):
        save(base_image(10 + k), root / "2025" / f"f{k}" / "a.jpg")
        save(blurred(base_image(20 + k)), root / "2025" / f"f{k}" / "blur.jpg")
    save(base_image(30), root / "2024" / "x.jpg")


@pytest.fixture(autouse=True)
def one_worker(monkeypatch):
    monkeypatch.setattr(config, "DECODE_WORKERS", 1)


def run(db, root, scope, steps=None, **kw):
    j = JobRunner(db, root, lambda: scope, app_root=root, **kw)
    assert j.start(steps)
    j.join(120)
    s = j.snapshot()
    assert not s["running"]
    return j, s


def steps_count(db, step):
    return db.conn().execute("SELECT COUNT(*) FROM steps WHERE step=?", (step,)).fetchone()[0]


def test_pipeline_runs_folder_by_folder(db, root):
    build(root)
    rebuilds = []
    j, s = run(db, root, ["2025"], on_rebuild=lambda: rebuilds.append(1))
    assert s["error"] is None
    assert s["folders_total"] == 3 and s["folders_done"] == 3
    assert s["done"] == s["total"] == 6
    assert s["candidates_ready"] is True and rebuilds
    assert steps_count(db, config.STEP_QUALITY) == 6                    # 2024 는 범위 밖
    assert db.conn().execute("SELECT COUNT(*) FROM reasons WHERE reason='blurry'").fetchone()[0] == 3
    assert folders_in_scope(db, Scope(["2025"])) == ["2025/f0", "2025/f1", "2025/f2"]


def test_resume_skips_finished_steps(db, root, monkeypatch):
    build(root)
    run(db, root, ["2025"])
    calls = []
    import phototidy.thumbs as th
    orig = th.thumb_job

    def spy(job):
        calls.append(job[0])
        return orig(job)
    monkeypatch.setattr(th, "thumb_job", spy)
    _, s = run(db, root, ["2025"])
    assert s["error"] is None and calls == []                          # 썸네일 다시 안 만듦


def test_cancel_stops(db, root):
    build(root)
    j = JobRunner(db, root, lambda: ["2025"], app_root=root)
    j.cancel_ev.set()
    j.start()                                                           # start 가 새 Event 를 만든다
    j.cancel()
    j.join(60)
    s = j.snapshot()
    assert not s["running"] and s["error"] is None
    assert steps_count(db, config.STEP_QUALITY) < 6 or s["folders_done"] <= 3


def test_vanished_file_marked_gone(db, root):
    build(root)
    run(db, root, ["2025"], steps=["scan"])
    victim = root / "2025" / "f1" / "a.jpg"
    victim.unlink()                                                    # 분석 사이에 이동된 것처럼
    _, s = run(db, root, ["2025"], steps=["meta", "thumbs", "quality"])
    assert s["error"] is None
    r = db.conn().execute("SELECT gone FROM items WHERE rel=?", ("2025/f1/a.jpg",)).fetchone()
    assert r["gone"] == 1


def test_file_not_found_inside_step_is_gone(db, root, monkeypatch):
    build(root)
    run(db, root, ["2025"], steps=["scan"])
    (root / "2025" / "f0" / "blur.jpg").unlink()
    import phototidy.meta as meta

    def boom(*a, **k):
        raise FileNotFoundError("사라짐")
    monkeypatch.setattr(meta, "run_meta", boom)
    _, s = run(db, root, ["2025"], steps=["meta"])
    assert s["error"] is None
    assert db.conn().execute("SELECT gone FROM items WHERE rel=?", ("2025/f0/blur.jpg",)).fetchone()["gone"] == 1
    assert db.conn().execute("SELECT gone FROM items WHERE rel=?", ("2025/f0/a.jpg",)).fetchone()["gone"] == 0


def test_faces_skipped_without_model(db, root, monkeypatch):
    build(root)

    class FakeFaces:
        read = 0

        @staticmethod
        def read_xmp_people(db, root):
            FakeFaces.read += 1

        @staticmethod
        def model_ready(app_root):
            return False

        @staticmethod
        def run_faces(*a, **k):
            raise AssertionError("모델 없으면 부르면 안 됨")
    monkeypatch.setattr(jobs, "load_faces", lambda: FakeFaces)
    _, s = run(db, root, ["2025"])
    assert s["error"] is None and FakeFaces.read == 1


def test_only_one_job(db, root):
    build(root)
    j = JobRunner(db, root, lambda: ["2025"], app_root=root)
    assert j.start()
    assert j.start() is False or not j.running()
    j.join(120)
