"""CLI: python -m phototidy {serve|scan|analyze|judge-export|judge-import|undo-batch}

scan · serve · undo-batch 동작. 나머지는 자리만 있다.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import preflight
from .db import open_db
from .scan import scan_into_db

PENDING = ("analyze",)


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
    je = sub.add_parser("judge-export", help="Claude 판단용 컨택트 시트를 만든다(전송 전 장수 확인용)")
    je.add_argument("--root", required=True)
    je.add_argument("--scope", nargs="*", default=None, help="루트 기준 하위 폴더들(생략하면 전체)")
    je.add_argument("--limit", type=int, default=None, help="최대 장수")
    je.add_argument("--reason", nargs="*", default=None, choices=("screenshot", "blurry", "dark"))
    ji = sub.add_parser("judge-import", help="verdicts.json 을 검증해 DB 에 반영")
    ji.add_argument("--root", required=True)
    ji.add_argument("--batch", required=True)
    ji.add_argument("--file", required=True)
    sv = sub.add_parser("serve", help="화면 서버 시작(127.0.0.1, 실행마다 토큰)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--root", default=None, help="시작하면서 고정할 루트(생략하면 화면에서 고름)")
    sv.add_argument("--no-browser", action="store_true", help="브라우저를 열지 않음(BROWSER=none 과 같음)")
    ub = sub.add_parser("undo-batch", help="이동 묶음 되돌리기(DB 가 없거나 깨졌으면 매니페스트만으로)")
    ub.add_argument("--root", required=True)
    ub.add_argument("--batch", required=True)
    ub.add_argument("--manifest-only", action="store_true", help="DB 를 쓰지 않고 매니페스트만으로")
    return ap


def cmd_serve(a: argparse.Namespace) -> int:
    import os
    import webbrowser

    from .server import ApiError, Server
    try:
        srv = Server(a.port, try_next=0 if a.port == 0 else 10)
    except OSError as e:
        print(f"중단: 포트를 열 수 없음 ({e})", file=sys.stderr)
        return 1
    if a.root:
        try:
            res = srv.app.set_root(a.root, confirm=True, force_lock=False)
        except ApiError as e:
            print(f"중단: {e.message}", file=sys.stderr)
            srv.close()
            return 1
        blocks = [w["text"] for w in res["preflight"]["warnings"] if w["level"] == "block"]
        if blocks:
            for b in blocks:
                print(f"중단: {b}", file=sys.stderr)
            srv.close()
            return 1
    url = srv.url + "#/start"
    print(url, flush=True)
    # 실행 표시: 아이콘 실행기(bin/launch.sh)가 이미 켜진 앱이면 새로 띄우지 않고 이 주소를 연다.
    running = srv.app.state_dir / "running.json"
    try:
        srv.app.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = running.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "url": url}), "utf-8")
        os.replace(tmp, running)
    except OSError:
        pass
    if not a.no_browser and os.environ.get("BROWSER", "").lower() not in ("none", "false", "0"):
        try:
            webbrowser.open(url)
        except Exception:                              # noqa: BLE001
            pass
    import signal

    def _stop(signum, frame):                          # 터미널 창 닫기·kill 에도 LOCK 을 풀고 끝낸다(P9)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    signal.signal(signal.SIGINT, _stop)
    srv.app.on_quit = lambda: os.kill(os.getpid(), signal.SIGTERM)   # 화면 "끝내기"
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()
        try:
            if json.loads(running.read_text("utf-8")).get("pid") == os.getpid():
                running.unlink()
        except (OSError, ValueError):
            pass
    return 0


def cmd_undo_batch(a: argparse.Namespace) -> int:
    from . import moves
    lk = preflight.acquire_lock(a.root)
    if not lk.ok:
        print(f"중단: LOCK {lk.status} {lk.info}", file=sys.stderr)
        return 1
    try:
        res = None
        if not a.manifest_only:
            try:
                db = open_db(a.root)
            except Exception as e:                     # noqa: BLE001
                print(f"DB 를 열 수 없어 매니페스트로 되돌립니다: {e}", file=sys.stderr)
                db = None
            if db is not None:
                try:
                    if db.conn().execute("SELECT 1 FROM moves WHERE batch=? LIMIT 1", (a.batch,)).fetchone():
                        res = moves.undo_batch(db, a.root, a.batch)
                finally:
                    db.close()
        if res is None:
            mp = moves.manifest_path(a.root, a.batch)
            if not mp.exists():
                print(f"중단: 매니페스트가 없음: {mp}", file=sys.stderr)
                return 1
            res = moves.undo_from_manifest(a.root, mp)
    finally:
        preflight.release_lock(a.root)
    print(json.dumps(res.to_dict(), ensure_ascii=False))
    return 0 if not res.failed else 1


def _local_serve(info: dict | None) -> bool:
    """LOCK 이 같은 맥의 살아 있는 다른 phototidy(보통 serve) 것인가."""
    import os
    import socket
    if not info or info.get("host") != socket.gethostname():
        return False
    pid = info.get("pid")
    return isinstance(pid, int) and pid != os.getpid() and preflight._pid_alive(pid)


def _with_db(root: str, fn, write: bool):
    """preflight(+쓰기면 LOCK) 후 fn(db, root). 종료코드·결과 반환.
    write = DB 나 `_organizer/` 에 쓰는 명령(judge-export 도 시트를 쓰므로 포함). 다른 맥이 쓰는 중이면 중단.
    같은 맥에서 살아 있는 serve 가 LOCK 을 잡고 있으면 막지 않고 LOCK 없이 진행(F5) — export 는 DB 읽기 +
    `_organizer/judge/` 쓰기, import 는 busy_timeout 으로 serve 와 DB 쓰기를 나눈다."""
    pf = preflight.run_preflight(root, confirm_outside_volumes=True)
    shared = write and _local_serve(pf.lock)
    errors = [m for m in pf.errors if not (shared and m.startswith("이미 실행 중인 phototidy"))]
    for m in errors:
        print(f"중단: {m}", file=sys.stderr)
    if errors:
        return 1
    if shared:
        print(f"앱(pid {pf.lock.get('pid')})이 켜져 있어 함께 씁니다.", file=sys.stderr)
        write = False                                   # 남의 LOCK — 잡지도 풀지도 않음
    if write:
        lk = preflight.acquire_lock(pf.root, force=False)
        if not lk.ok:
            if lk.status == "other_host":
                print(f"중단: 다른 맥({lk.info.get('host')})에서 이 폴더를 쓰는 중입니다 (LOCK {lk.info.get('time')})",
                      file=sys.stderr)
            else:
                print(f"중단: phototidy 가 이미 실행 중입니다 (pid {lk.info.get('pid')}), 앱을 끈 뒤 다시 실행하세요",
                      file=sys.stderr)
            return 1
    try:
        db = open_db(pf.root)
        try:
            return fn(db, pf.root)
        finally:
            db.close()
    finally:
        if write:
            preflight.release_lock(pf.root)


def cmd_judge_export(a: argparse.Namespace) -> int:
    from . import claude_judge

    def run(db, root):
        r = claude_judge.export(db, root, a.scope, reasons=a.reason, limit=a.limit)
        print(f"대상 {r['count']}장 · 시트 {r['sheets']}장 · 폴더 {r['dir']}")
        if r["count"]:
            print(f"batch {r['batch']}")
            print("내용을 확인한 뒤 스킬에서 시트를 읽게 하세요.")
        return 0
    return _with_db(a.root, run, write=True)           # _organizer/judge/ 에 쓴다 → LOCK


def cmd_judge_import(a: argparse.Namespace) -> int:
    from . import claude_judge

    def run(db, root):
        try:
            r = claude_judge.import_verdicts(db, root, a.batch, a.file)
        except ValueError as e:
            print(f"중단: {e}", file=sys.stderr)
            return 1
        print(f"반영 {r['accepted']}건 · 거부 {len(r['rejected'])}건")
        for x in r["rejected"]:
            print(f"거부: 시트 {x['sheet']} 칸 {x['n']}, {x['why']}", file=sys.stderr)
        return 0
    return _with_db(a.root, run, write=True)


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
    if a.cmd == "serve":
        return cmd_serve(a)
    if a.cmd == "undo-batch":
        return cmd_undo_batch(a)
    if a.cmd == "judge-export":
        return cmd_judge_export(a)
    if a.cmd == "judge-import":
        return cmd_judge_import(a)
    print(f"'{a.cmd}' 는 아직 구현 전입니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
