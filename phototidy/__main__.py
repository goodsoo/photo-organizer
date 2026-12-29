"""CLI: python -m phototidy {serve|scan|analyze|judge-export|judge-import|undo-batch}

이번 단계(T1)는 scan 만 동작. 나머지는 자리만 있다.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import preflight
from .db import open_db
from .scan import scan_into_db

PENDING = ("serve", "analyze", "judge-export", "judge-import", "undo-batch")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="phototidy", description="하드 사진 정리")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in PENDING:
        sp = sub.add_parser(name, help="(아직 구현 전)")
        sp.add_argument("rest", nargs="*")
    sc = sub.add_parser("scan", help="범위를 나열해 DB 에 반영(증분)")
    sc.add_argument("--root", required=True, help="사진 폴더(예: /Volumes/WD 150603/사진)")
    sc.add_argument("--scope", nargs="*", default=None, help="루트 기준 하위 폴더들(생략하면 전체, `_` 폴더 제외)")
    sc.add_argument("--yes", action="store_true", help="/Volumes 밖 루트·다른 맥 LOCK 확인을 건너뜀")
    sc.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    return ap


def cmd_scan(a: argparse.Namespace) -> int:
    pf = preflight.run_preflight(a.root, confirm_outside_volumes=a.yes)
    for w in pf.warnings:
        print(f"경고: {w}", file=sys.stderr)
    if pf.errors:
        for m in pf.errors:
            print(f"중단: {m}", file=sys.stderr)
        return 1
    if pf.needs_confirm and not a.yes:
        for m in pf.needs_confirm:
            print(f"확인 필요: {m} (--yes 로 진행)", file=sys.stderr)
        return 2
    lk = preflight.acquire_lock(pf.root, force=a.yes)
    if not lk.ok:
        print(f"중단: LOCK {lk.status} {lk.info}", file=sys.stderr)
        return 1
    try:
        db = open_db(pf.root)
        try:
            summary = scan_into_db(db, pf.root, a.scope)
        finally:
            db.close()
    finally:
        preflight.release_lock(pf.root)
    if a.json:
        print(json.dumps(summary.to_dict(), ensure_ascii=False))
    else:
        print(f"전체 {summary.total} · 새 {summary.new} · 변경 {summary.changed} · 그대로 {summary.unchanged} · "
              f"복귀 {summary.revived} · 사라짐 {summary.gone} · 이어붙임 {len(summary.rejoined)}")
        for w in summary.warnings:
            print(f"경고: {w}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if a.cmd == "scan":
        return cmd_scan(a)
    print(f"'{a.cmd}' 는 아직 구현 전입니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
