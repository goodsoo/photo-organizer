"""T2 공용 헬퍼: 취소 판정·풀 실행·steps 기록·item_meta 보조 테이블."""
from __future__ import annotations

import os
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from typing import Callable, Iterable, Iterator

from . import config

ITEM_META_SQL = """
CREATE TABLE IF NOT EXISTS item_meta (
  item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
  make TEXT, model TEXT, has_gps INTEGER,
  sha_size INTEGER, sha_mtime INTEGER      -- quality.sha256 이 어느 (size, mtime) 에서 계산됐는지
);
"""


def ensure_tables(db) -> None:
    c = db.conn()
    c.execute(ITEM_META_SQL)


def cancelled(cancel) -> bool:
    if cancel is None:
        return False
    if hasattr(cancel, "is_set"):
        return bool(cancel.is_set())
    return bool(cancel())


def abs_path(root, rel: str) -> str:
    return os.path.join(str(root), rel)


def mark_step(c, item_id: int, step: str) -> None:
    c.execute("INSERT INTO steps(item_id, step, ver) VALUES(?,?,?) "
              "ON CONFLICT(item_id, step) DO UPDATE SET ver=excluded.ver",
              (item_id, step, config.STEP_VERSIONS[step]))


def pending_items(db, step: str, item_ids: Iterable[int] | None = None,
                  kinds: tuple[str, ...] | None = None) -> list:
    """step 이 아직 안 끝난(없거나 버전이 낮은) gone=0 항목 행들. id 순."""
    ver = config.STEP_VERSIONS[step]
    rows = db.conn().execute(
        "SELECT i.* FROM items i LEFT JOIN steps s ON s.item_id=i.id AND s.step=? "
        "WHERE i.gone=0 AND (s.ver IS NULL OR s.ver<?) ORDER BY i.id", (step, ver)).fetchall()
    if item_ids is not None:
        want = set(item_ids)
        rows = [r for r in rows if r["id"] in want]
    if kinds:
        rows = [r for r in rows if r["kind"] in kinds]
    return rows


def mark_gone(db, item_id: int) -> None:
    with db.transaction() as c:
        c.execute("UPDATE items SET gone=1 WHERE id=?", (item_id,))


def pool_map(fn: Callable, jobs: list, workers: int, cancel=None) -> Iterator:
    """jobs 를 fn 으로 병렬 처리해 끝나는 대로 결과를 내준다. workers<=1 이면 같은 프로세스에서 순차.
    fn 과 jobs 는 pickle 가능해야 한다. 취소되면 남은 작업은 버린다."""
    if workers <= 1 or len(jobs) <= 1:
        for j in jobs:
            if cancelled(cancel):
                return
            yield fn(j)
        return
    it = iter(jobs)
    with ProcessPoolExecutor(workers) as ex:
        pending: set = set()

        def fill() -> None:
            while len(pending) < workers * 3 and not cancelled(cancel):
                j = next(it, None)
                if j is None:
                    return
                pending.add(ex.submit(fn, j))

        fill()
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for f in done:
                pending.discard(f)
                yield f.result()
            if cancelled(cancel):
                for f in pending:
                    f.cancel()
                break
            fill()
