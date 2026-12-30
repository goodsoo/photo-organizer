#!/bin/bash
# 하드 사진 정리(phototidy) 실행 — 더블클릭용. 첫 실행이면 .venv.nosync 를 만든다.
cd "$(dirname "$0")" || exit 1
PY=".venv.nosync/bin/python"

ok_py() { [ -x "$PY" ] && "$PY" -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,14) else 1)' 2>/dev/null; }

if ! ok_py; then
  echo "처음 실행이라 파이썬 환경(.venv.nosync, 3.14)을 만듭니다…"
  if command -v uv >/dev/null 2>&1; then
    uv venv -p 3.14 .venv.nosync && uv pip install --python "$PY" -r requirements.txt || { echo "설치 실패"; read -r -p "엔터를 누르면 닫힙니다"; exit 1; }
  elif command -v python3.14 >/dev/null 2>&1; then
    python3.14 -m venv .venv.nosync && "$PY" -m pip install -r requirements.txt || { echo "설치 실패"; read -r -p "엔터를 누르면 닫힙니다"; exit 1; }
  else
    echo "파이썬 3.14 를 찾지 못했습니다. 터미널에서 'brew install uv' (또는 'brew install python@3.14') 후 다시 실행하세요."
    read -r -p "엔터를 누르면 닫힙니다"
    exit 1
  fi
fi

exec "$PY" -m phototidy serve
