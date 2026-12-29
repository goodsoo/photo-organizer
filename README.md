# 하드 사진 정리 (phototidy)

하드에 쌓인 사진에서 지워도 될 후보(완전 중복·비슷한 사진·스크린샷·흐림·어두움)를 찾고, 사람 얼굴을 묶어 이름을 붙인다. **지우지 않고** `_삭제예정/` 으로 옮기며 언제든 되돌릴 수 있다. 정본 명세: `docs/PHOTOTIDY-SPEC.md`.

## 실행

더블클릭: `/Users/angel/Library/Mobile Documents/com~apple~CloudDocs/projects/photo-organizer/.claude/worktrees/night-2026-12-29/하드사진정리.command`
(브랜치 `night/2026-12-29` — 아직 main 에 안 합쳐짐.) 터미널이면:

```bash
cd "/Users/angel/Library/Mobile Documents/com~apple~CloudDocs/projects/photo-organizer/.claude/worktrees/night-2026-12-29" && ./하드사진정리.command
```

첫 실행은 `.venv.nosync`(파이썬 3.14)를 만들어 패키지를 설치한다. 터미널에 `http://127.0.0.1:…/?t=토큰` 주소가 나오고 브라우저가 열린다(실행마다 토큰이 바뀜 — 예전 탭은 새로 열어야 함).

- **첫 실행은 설치로 몇 분 걸린다.** 실패하면 그 터미널 창의 메시지를 그대로 Claude 에게 보여 주세요.
- **하드 A** = 미러용 두 번째 하드(WD 230710). 아래 "주의"의 rsync 미러 대상이다.
- **Claude 판단 스킬은 앱을 켠 채로 써도 된다.** 같은 맥에서 앱이 LOCK 을 잡고 있어도 `judge-export`/`judge-import` 는 함께 돈다(다른 맥이 쓰는 중이면 중단).
- **디스크 여유**: 앱 폴더의 얼굴 모델 시험 사본 `.models-testcopy.nosync/`(약 2.4GB)는 지워도 된다. 이름을 `.models.nosync` 로 바꾸면 모델 받기 없이 바로 얼굴 분석이 된다 — 그렇게 쓸지는 라이선스(아래 "얼굴 모델")를 보고 캡틴이 판단.

## 첫 사용 순서

하드 연결 → **시작** 탭에서 `/Volumes/<하드>/…/사진` 고르기 → 범위에 연도 하나 체크 → **분석** → **정리 후보** → **사람**(얼굴 모델 받기는 선택).

## 안전

- 지우지 않는다: `_삭제예정/` 으로 옮기고(원래 상대경로 유지), **기록** 탭에서 되돌린다.
- ★5 사진은 후보에서 제외. 원본 파일은 불변.
- xmp 는 추가만 하고 백업은 `_organizer/xmp-backup/`.
- 분석 데이터는 하드 안 `_organizer/` 에 둔다(LOCK 포함).

## 주의

- 하드 A 로 rsync 미러할 때 `_organizer`·`_삭제예정` 도 복사된다(원치 않으면 제외). 단 `rsync --delete` 로 `_삭제예정` 을 제외하면, 옮긴 사진이 원위치에서 사라졌으니 하드 A 쪽 사본이 지워질 수 있다 — 되돌릴 가능성이 있는 동안엔 `--delete` 를 쓰지 않거나 `_삭제예정` 을 같이 복사한다.
- osxphotos 로 다시 export 하면 사이드카(xmp)가 덮어써져 앱이 쓴 이름이 사라질 수 있다.
- xmp 에 이름을 기록한 뒤 얼굴 지정을 거절해도 xmp 이름은 남는다(기록 탭에서 되돌리기).
- 별점 1~4 사진은 일괄 버림에서 빠진다(안전 쪽 선택).
- 완전중복은 정보(인물·위치·RAW·편집본·라이브 영상)가 많은 사본을 남겨요. 그래서 이벤트 폴더 쪽 사본이 버림 후보가 될 수도 있어요.
- 이름(인물)은 xmp 에 기록한 뒤에 폴더 이름을 바꾸는 게 안전하다. 기록 전에 바꾸면 앱이 붙인 확정 이름이 "제안"으로 내려가 다시 확인해야 한다(결정은 이어지지 않음).
- 분석이 도는 동안엔 옮기기·xmp 기록·되돌리기를 할 수 없다(버림/남김 표시는 된다).
- Finder 로 사진을 **원래 폴더로** 되돌리면 다음에 앱을 열 때 함께 옮겨졌던 영상·xmp 도 원위치로 돌아와요(같은 이름이 있으면 번호가 붙고 기록 탭에 경고). 다른 폴더로 꺼내면 함께 옮겨졌던 영상·xmp 는 `_삭제예정` 에 남으니 기록 탭 경고를 보고 직접 옮기세요.

## 얼굴 모델 (선택)

InsightFace `buffalo_l`. 라이선스 원문:

> The pretrained models provided with this library are for non-commercial research only
> For open-sourced face recognition models (e.g., buffalo_l package), please contact recognition-oss-pack@insightface.ai for licensing.

사람 탭의 "모델 받기"가 `https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip` 을 받아 워크트리의 `.models.nosync/` 에 푼다. 크기는 약 280MB(추정, 미확인). 개인 사용 범위에서만 쓴다.

## Claude 판단 (선택)

스크린샷·문서 후보를 Claude 가 시트로 보고 지울 만한지 제안한다. 캡틴이 직접 한 번 설치:

```bash
ln -s "/Users/angel/Library/Mobile Documents/com~apple~CloudDocs/projects/photo-organizer/.claude/worktrees/night-2026-12-29/skills/photo-tidy" ~/.claude/skills/photo-tidy
```

개인 계정 Claude Code 에서만 쓴다(회사 `~/.claude-b` 아님). 사진 이미지가 Claude 로 전송되므로 보내기 전 장수를 확인한다. 절차는 `skills/photo-tidy/SKILL.md`.

## 외부 다운로드

- 패키지(`requirements.txt`, PyPI): pillow, pillow-heif, numpy, scikit-learn, onnxruntime, insightface, pyobjc-framework-Vision, pyobjc-framework-Quartz, pytest
- 파이썬 3.14 / uv(없으면 `brew install uv`)
- 얼굴 모델 zip(위 URL, 선택)

## CLI

```bash
PY=.venv.nosync/bin/python; R="/Volumes/<하드>/…/사진"
$PY -m phototidy scan --root "$R" --scope 2025
$PY -m phototidy judge-export --root "$R" --scope 2025 --limit 200
$PY -m phototidy judge-import --root "$R" --batch <batch> --file verdicts.json
$PY -m phototidy undo-batch --root "$R" --batch <batch>
```

(분석 단계는 화면의 **분석** 버튼. `serve --root "$R"` 로 루트를 고정해 시작할 수도 있다.)

---

# 사진 이벤트 자동 정리기 (기존 도구)


흩어진 수천~수만 장의 사진을 **사람이 기억하는 이벤트 단위**로 자동 정리한다
(`2021-09-17_175628`). 거창한 AI 없이 **촬영시각의 시간 간격**만으로 이벤트를
잘라낸다 — 몰아 찍다 몇 시간 끊기면 거기가 이벤트 경계.

> 핵심 철학: **사진은 두 번 못 찍는 데이터 → 데이터 손실 절대 불가.**
> 원본은 절대 안 건드리고, 복사만 하며, 사본마다 sha256으로 검증한다.

## 빠른 시작

```bash
brew install exiftool          # 메타데이터 추출(필수)
python3 -m venv .venv && .venv/bin/pip install Pillow pillow-heif
```

**웹 앱 (추천 — 터미널 불필요):** Finder에서 `사진정리.command` 더블클릭
→ 브라우저에서 폴더 선택 → 미리보기 → 복사 → 유사 사진 정리까지 한 화면에서.

**CLI:**
```bash
.venv/bin/python organize.py <원본폴더> <목적지> --dry-run   # 계획만 출력
.venv/bin/python organize.py <원본폴더> <목적지> --copy      # 실제 복사
.venv/bin/python organize.py <목적지> --review-similar       # 유사 사진 정리
```

## 무엇을 하나

1. **촬영시각 추출** — exiftool 일괄 호출. 사진은 `DateTimeOriginal`, 영상은
   `CreationDate`. 시각 없거나 깨진 값은 `_분류안됨/`으로 격리(파일시각으로
   추정하지 않음).
2. **라이브포토 짝 묶기** — `IMG_1234.HEIC` + `.MOV`를 한 덩어리로(절대 안 갈라짐).
3. **이벤트 분할** — 4시간(`--gap-hours`) 넘게 끊기면 새 이벤트.
4. **쓰레기 거름** — 스크린샷·배경화면·아트워크 등 이름 패턴은 `_기타/`로
   (진짜 사진은 EXIF가 없어도 날짜로 정리).
5. **안전 복사** — `.tmp`에 쓰며 sha256 계산 → fsync → 되읽어 검증 → 원자적 rename.
   재실행해도 중복 0(멱등). SQLite 맨페스트에 모든 복사를 기록.
6. **유사 사진 정리** — 비슷한 묶음에서 맘에 드는 것만 고르면 나머지를
   `_삭제예정/`(휴지통)으로 **이동**. 영구삭제는 사용자가 직접.

## 안전장치

- 원본 무손상 · dry-run 무쓰기 · 멱등 — 테스트로 보증 (`pytest`).
- 복사 후 sha256 검증(`--no-verify`로 해제 가능).
- 여유공간 사전 점검, exFAT 4GB 한계 격리.
- **자동 삭제 없음.** 유사 정리도 휴지통 이동까지만.

## 설계

전체 설계·결정 근거는 [`DESIGN.md`](DESIGN.md), 후속 작업은 [`TODOS.md`](TODOS.md).

## 테스트

```bash
.venv/bin/python -m pytest
```
