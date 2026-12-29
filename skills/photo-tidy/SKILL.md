---
name: photo-tidy
description: 하드 사진 정리 앱(phototidy) 실행 안내와 Claude 판단 단계. "하드 사진 정리", "사진 정리 앱 켜줘", "스크린샷 후보 Claude 가 봐줘" 같은 요청에 쓴다.
---

# photo-tidy

워크트리 `W` = `/Users/angel/Library/Mobile Documents/com~apple~CloudDocs/projects/photo-organizer/.claude/worktrees/night-2026-12-29` (main 에 합쳐지면 `projects/photo-organizer`). 파이썬 = `W/.venv.nosync/bin/python`.

## 절차

1. **계정 확인**: `echo $CLAUDE_CONFIG_DIR` 가 `.claude-b` 를 포함하면(회사 계정) 중단하고 "개인 계정 세션에서 하세요"라고 알린다. 사진을 회사 계정으로 보내지 않는다.
2. **앱 실행 안내**: 캡틴에게 `W/하드사진정리.command` 더블클릭(또는 `cd "W" && ./하드사진정리.command`)을 안내한다. 첫 실행은 환경을 만들어 오래 걸릴 수 있다.
3. **Claude 판단**(캡틴이 원할 때만):
   1. 하드의 사진 루트(`/Volumes/<하드>/…/사진`)와 범위(연도 폴더)를 캡틴에게 묻는다. 앱 서버가 켜져 있으면 LOCK 때문에 실패할 수 있으니 분석 후 서버를 끈 상태에서 실행한다.
   2. `cd "W" && .venv.nosync/bin/python -m phototidy judge-export --root "<루트>" --scope <연도> [--limit N]` 실행. 출력의 `대상 N장 · 시트 M장 · 폴더 …` 와 batch 를 캡틴에게 보이고 **"이 N장(시트 M장)을 Claude 에게 보낼까요?"** 로 확인한다. 한 줄 경고: 스크린샷·문서에는 신분증·계좌 등이 섞여 있을 수 있다.
   3. 확인을 받은 뒤에만 `<폴더>/sheet-NN.jpg` 를 Read 하고, 같은 폴더의 `INSTRUCTIONS.md` 형식대로 `verdicts.json` 을 쓴다. 사람 이름·신원을 판정하지 않고, 민감한 내용(번호·이름·숫자)을 note 에 옮겨 적지 않는다. 모르겠으면 `unsure`.
   4. `.venv.nosync/bin/python -m phototidy judge-import --root "<루트>" --batch <batch> --file <verdicts.json>` 실행 후 "반영 N건 · 거부 M건" 을 보고한다. 이후 화면의 정리 후보 탭에서 캡틴이 최종 결정한다.
4. **몇 달 주기 흐름 안내**: 에어맥에서 사진앱 → 하드로 이사(brain `public/development/knowledge/icloud-photo-archive-workflow` 절차) → Pro 에서 이 앱으로 정리.
