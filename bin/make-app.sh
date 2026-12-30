#!/bin/bash
# ~/Applications/사진정리.app 을 만든다(Spotlight·Launchpad·Dock 에서 실행). 다시 실행하면 덮어쓴다.
cd "$(dirname "$0")" || exit 1
OUT="$HOME/Applications/사진정리.app"
mkdir -p "$HOME/Applications"
/usr/bin/osacompile -o "$OUT" "사진정리.applescript" && echo "만듦: $OUT"
