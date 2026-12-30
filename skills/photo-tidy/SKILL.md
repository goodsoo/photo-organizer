---
name: photo-tidy
company: false
description: 하드 사진 정리 앱(phototidy)을 켜고, 스크린샷·문서 후보를 Claude 가 직접 보고 지울지 제안한다. "사진 정리", "하드 사진 정리 켜줘", "스크린샷 후보 봐줘", "Claude 가 사진 판단해줘" 같은 요청에 쓴다.
---

# photo-tidy

앱 폴더 `A` = `~/Library/Mobile Documents/com~apple~CloudDocs/projects/photo-organizer` 에 `bin/launch.sh` 가 있으면 그것, 없으면 `A/.claude/worktrees/night-2026-12-29`(밤 작업 브랜치, main 에 합치기 전). 파이썬 = `A/.venv.nosync/bin/python`.

캡틴이 할 일을 늘리지 않는다 — 경로·연도·명령을 캡틴에게 묻거나 넘기지 말고, 알아낼 수 있는 건 직접 알아내서 한다.

## 앱 켜기 / 끄기

- 켜기: `open ~/Applications/사진정리.app` (없으면 `bash "A/bin/make-app.sh"` 로 만든 뒤 연다). 이미 켜져 있으면 그 화면이 다시 열린다.
- 끄기: 화면 위쪽 **끝내기**. 그 뒤 하드를 빼도 된다.

## Claude 판단 (스크린샷·문서 후보)

1. **계정 확인**: `echo $CLAUDE_CONFIG_DIR` 가 `.claude-b` 를 포함하면(회사 계정) 중단하고 "개인 계정 세션에서 하세요"라고 알린다.
2. **루트·범위는 직접 찾는다**: 루트 = `A/.state.nosync/last_root.json` 의 `path`(그 폴더가 지금 있어야 함 — 없으면 "하드를 꽂아 주세요" 한 줄). 범위 = 캡틴이 말한 연도, 말 안 했으면 루트 아래 `_organizer/` DB 에서 분석된 연도 중 가장 최근(`sqlite3` 로 확인, 모르겠으면 그 연도 하나만 물어본다). 앱이 켜져 있어도 된다(같은 맥이면 함께 돈다).
3. `cd "A" && .venv.nosync/bin/python -m phototidy judge-export --root "<루트>" --scope <연도>` → 출력의 `대상 N장 · 시트 M장` 을 보이고 "이 N장을 볼게요" 로 한 번만 확인(스크린샷엔 신분증·계좌가 섞일 수 있음).
4. `<폴더>/sheet-NN.jpg` 를 Read 하고 같은 폴더 `INSTRUCTIONS.md` 형식대로 `verdicts.json` 을 쓴다. 사람 신원을 판정하지 않고, 민감한 내용(번호·이름·숫자)을 note 에 옮기지 않는다. 모르겠으면 `unsure`.
5. `.venv.nosync/bin/python -m phototidy judge-import --root "<루트>" --batch <batch> --file <verdicts.json>` → "반영 N건" 보고, 앱이 꺼져 있으면 켜서 **정리 후보** 탭에서 확인하게 한다(최종 결정은 캡틴).

## 몇 달 주기 흐름

에어맥: 사진앱 → 하드로 이사(brain `public/development/knowledge/icloud-photo-archive-workflow`). Pro: 하드를 꽂고 이 앱으로 정리. Pro 에는 iCloud 사진을 연결하지 않는다(캡틴이 원치 않음).
