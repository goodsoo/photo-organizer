#!/bin/bash
# 사진정리 앱 아이콘(~/Applications/사진정리.app)이 부르는 실행기 — 터미널 창 없이 켠다.
# - 이미 켜져 있으면 새로 띄우지 않고 그 화면을 연다.
# - 처음이라 파이썬 환경이 없으면 설치 과정이 보이도록 하드사진정리.command 를 터미널로 연다.
# - 끌 때는 화면 위쪽 "끝내기" 버튼.
cd "$(dirname "$0")/.." || exit 1
APP="$(pwd)"
PY="$APP/.venv.nosync/bin/python"
STATE="$APP/.state.nosync"
RUN="$STATE/running.json"
LOG="$STATE/server.log"
mkdir -p "$STATE"

alert() {
  /usr/bin/osascript -e "display alert \"사진정리\" message \"$1\" as warning" >/dev/null 2>&1
}

# 1) 이미 켜져 있으면 그 화면을 연다
if [ -f "$RUN" ]; then
  pid=$(/usr/bin/plutil -extract pid raw -o - "$RUN" 2>/dev/null)
  url=$(/usr/bin/plutil -extract url raw -o - "$RUN" 2>/dev/null)
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && ps -p "$pid" -o command= | grep -q "phototidy serve"; then
    /usr/bin/open "$url"
    exit 0
  fi
  rm -f "$RUN"
fi

# 2) 파이썬 환경이 없으면 설치 화면(터미널)으로
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,14) else 1)' 2>/dev/null; then
  /usr/bin/open -a Terminal "$APP/하드사진정리.command"
  exit 0
fi

# 3) 터미널 없이 켠다(화면은 serve 가 브라우저로 연다)
nohup "$PY" -m phototidy serve >"$LOG" 2>&1 </dev/null &
spid=$!
for _ in $(seq 1 40); do
  [ -f "$RUN" ] && exit 0
  kill -0 "$spid" 2>/dev/null || break
  sleep 0.25
done
if ! kill -0 "$spid" 2>/dev/null; then
  msg=$(tail -n 3 "$LOG" | tr '"\\' "'/")
  alert "앱을 켜지 못했어요.\n\n$msg\n\n기록: $LOG"
  exit 1
fi
exit 0
