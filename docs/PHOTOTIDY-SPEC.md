출처: archive plan.md v3 + §12·§13, 2026-12-29

# PHOTOTIDY 구현 명세 (단일 정본)

이 문서는 계획서 본문 + §11(기록) + §12(r2) + §13(r3)을 우선순위(§13 > §12 > 본문)대로 합친 **한 벌의 명세**다. 구현 에이전트는 이 문서만 따른다(원 계획서 본문의 옛 문장은 따르지 않는다). 숫자 임계값은 "(제안)" 으로 표시했고 계획서에 없는 내용은 넣지 않았다.

- 저장소: `projects/photo-organizer` (기준 `fc1fffa`, 브랜치 `night/2026-12-29`, 워크트리 `.claude/worktrees/night-2026-12-29`)
- 화면 정본은 이 문서(`ux-direction.md` 와 다르면 이 문서).

## 1. 목표

캡틴이 Pro 맥에 외장 HDD(5TB HFS+ `WD 260618`, 정본 `WD 150603/사진/<연도>/`)를 꽂고 **워크트리 안** `하드사진정리.command`(절대경로는 README 맨 위) 더블클릭 → 브라우저에서:

1. 루트 = `…/사진` 폴더 선택, 범위 = 그 아래 폴더 체크(기본은 아무것도 체크 안 됨, 캡틴이 연도 하나를 체크 — 추천 문구 없음) → **환경 점검**(파일시스템·쓰기·잠금) 결과.
2. **분석** 시작 → 진행률(스캔 → 메타 → 썸네일 → 품질·장면 → 얼굴). 멈춰도 다음에 이어서.
3. **정리 후보** 탭: 첫 폴더 처리가 끝나면 열리고 계속 쌓인다. 이유별로 보며 사진마다 버림/남김 → 바구니 → 확인 1회 → `_삭제예정/` 으로 이동. 되돌리기 가능.
4. **사람** 탭: 기존 xmp 이름은 모델 없이도 보임. "모델 받기"(라이선스 문구 확인 후) → 얼굴 분석 → 이름 제안 확인/거절, 이름 없는 묶음에 이름 붙이기 → "xmp 에 기록"(되돌리기 가능).
5. (선택) **Claude 판단**: 캡틴이 Claude Code(개인 계정)에서 `/photo-tidy` 스킬을 부르면 애매한 후보를 컨택트 시트로 보고 판정 → 앱의 "Claude 판단" 이유로 들어옴.
6. 다음 번엔 새 사진만 분석, 내린 결정·이름은 유지.

배경: 하드 사진은 대부분 메타데이터 없는 파일 덤프이고, 최근 이사분(2025 9,702장, 2026 1~11월)은 osxphotos `.xmp` 사이드카에 인물(`PersonInImage`·`mwg-rs:Regions`)·GPS·`자동/…` 키워드·즐겨찾기(`xmp:Rating 5`)가 있다. 기존 앱(2026-06)은 "덤프 → 이벤트 폴더 복사 + 유사사진 리뷰"만 하며 제자리 분석·사람·xmp·상태 기억이 없다.

## 2. 하지 않을 것

- 기존 `app.py`·`organize.py`·`review_similar.py`·`사진정리.command` 수정(복사 모드는 그대로 — 회귀 방지). 기존 `app.py` 의 보안 구멍(감사 3.4)은 TODOS 에 남긴다.
- 지도, 장면별 폴더 이동, 요약 전용 화면, 덤프 복사 화면 이식, 임계값 재보정 화면, 인물 별칭, 눈 감음 판정.
- 장면 라벨을 xmp 에 쓰기(DB 에만). **장면 설명(Claude)·장면 라벨 화면은 이번 범위 밖**: Apple Vision 라벨은 DB 에만 두고 스크린샷 판정에만 쓴다. README '보류한 것'에 기록.
- 파일 영구 삭제(이동만), iCloud/사진 앱 연결(Pro = 회사 맥, 캡틴 금지), 동영상 내용 분석, 원본 파일 쓰기.
- Claude API 키 경로(키 없음) — TODOS.
- "Claude 에게 물어보기" 표시 기능(대상은 이유 기준만). 시작 탭의 "지난 기록 요약 숫자". 다크 모드. 웹폰트 번들.
- DBSCAN 30,000 얼굴 분할(TODOS). 모델 체크섬 검증(TODOS).

## 3. 원칙 P1~P9 (최종 규칙)

- **P1 명시적 버림만 이동.** 결정은 사진(항목) 단위 3상태 미결정/버림/남김(이유 행이 아니라 항목 하나에 결정 하나, 어느 탭에서 정해도 같음). 이동은 바구니 확인창 1회 뒤. 일괄 버튼은 "보이는 **미결정** 항목을 버림으로 표시"까지이며, 허용 범위는 §9.2 의 일괄 규칙이 정한다: "제안대로"는 완전중복 묶음에만, "이 페이지 미결정 → 버림"은 완전중복·스크린샷 라벨 ≥ 0.8 페이지에만, 흐림·어두움은 일괄 없음, 이름 붙은 얼굴·xmp 정보 있는 사진은 일괄에서 빠진다.
- **P2 보호 대상.** ★5(Rating 5), xmp 파싱 실패, 이름 붙은 얼굴이 있는 사진은 확인창에 별도 줄. ★5·파싱 실패는 **후보에서 제외**하고 이동 직전에 다시 확인.
- **P3 원본 불변.** 사진 파일은 읽기만. 태그는 사이드카.
- **P4 xmp 안전 쓰기.** 쓰기 묶음마다 대상 사이드카를 `_organizer/xmp-backup/<batch>/<rel>` 로 복사 → 병합(추가만) → 모든 네임스페이스 접두 등록·xpacket 래퍼 유지 → 임시 파일에 쓰고 **보존 검증**(쓰기 전 (경로,값) 집합 ⊆ 쓰기 후) → `os.replace` → DB 기록. 같은 얼굴 영역(IoU ≥ 0.3)에 다른 이름이면 쓰지 않고 "충돌". 거절은 DB 에만. **묶음 되돌리기 = 이 묶음이 추가한 값만 제거**(xmp_writes 에 추가한 값 기록, 이후 다른 묶음이 같은 파일에 써도 되돌릴 수 있음, 제거 후에도 보존 검증 원래 값 ⊆ 결과). 새로 만든 사이드카는 되돌릴 때 `_organizer/xmp-backup/<batch>/` 로 **이동**(삭제 아님). (옛 "백업 복원·그 뒤 파일이 바뀌었으면 거부"는 폐기.)
- **P5 이동 안전.** 이동 묶음 = 사진 + 동반 파일(§4 scan). 순서 = ① DB 에 의도 기록 커밋 + `_삭제예정/.batches/<batch>.json` 매니페스트 ② 파일마다 목적지 존재 검사(대소문자 무시·NFC) → 있으면 묶음 전체에 같은 접미사 → `renamex_np(RENAME_EXCL)`(ctypes, 실패 시 거부) ③ 완료 표시. 볼륨(st_dev) 다르면 거부. 이동 직전 재검증은 §4 moves 의 목록. 되돌리기도 같은 규칙(원위치에 파일 있으면 접미사), 되돌린 항목 결정은 미결정으로. 시작 때 reconcile.
- **P6 개인 데이터는 하드 안.** 썸네일·DB·임베딩·판정·xmp 백업 = `<루트>/_organizer/`. venv·모델(개인 데이터 아님) = 워크트리 `.venv.nosync/`·`.models.nosync/`(iCloud 동기화 제외).
- **P7 Claude 전송 통제.** 개인 계정 Claude Code 세션에서만(스킬이 `CLAUDE_CONFIG_DIR` 이 회사 `~/.claude-b` 면 중단 — 지시문 수준이라는 점을 README 에 한 줄). 후보 중 judge-export 대상만, 장수 먼저 보이고 확인 후 Read. 사람 이름 판정 요청 안 함. 스크린샷·문서에 신분증·계좌가 섞일 수 있음을 스킬 첫 안내에 한 줄.
- **P8 서버 보안.** 127.0.0.1, 실행마다 토큰(URL 로 1회 전달 → 헤더 `X-Token` 필수), Host/Origin 검사, 루트는 서버가 세션 시작 때 고정, 사진은 id 로만 주고받음(경로 받지 않음).
- **P9 단일 실행.** `_organizer/LOCK`(pid·호스트·시각). 같은 호스트에서 pid 가 살아 있으면 시작 거부. 다른 호스트의 LOCK 은 "다른 맥에서 사용 중(시각)" 표시 + [그래도 열기] 확인. 중첩 루트(조상·자손에 `_organizer`)면 경고하고 조상 루트를 권함.

## 4. 모듈별 명세

패키지 `phototidy/` (기존 파일 무수정). 테스트 `tests/`(합성 픽스처, 통합은 hdiutil HFS+ 이미지 위). `requirements.txt` 버전 고정. `하드사진정리.command`(`.venv.nosync`(3.14) 확인 → serve; 없으면 `uv venv -p 3.14` 로 만들고, 있으면 바로 serve). `skills/photo-tidy/SKILL.md`.

`__main__.py` — CLI: `serve | scan | analyze | judge-export | judge-import | undo-batch`.

### config.py
확장자·제외 규칙·임계값 전부 여기. 임계값은 모두 "제안"이며 이 문서 각 절의 (제안) 표기 값이 기본값.

### preflight.py
statfs 종류(ntfs → 중단, exfat/msdos → 경고; exFAT `._*` 동반은 경고만), 쓰기·rename 시험, 여유 공간, LOCK(P9), 중첩 루트.
- 루트 거부: 경로에 `Mobile Documents`·`CloudDocs`·`.photoslibrary` 포함, 홈 폴더 자체, 또는 `~/Library`(홈 아래 `Library/` 만 — 다른 경로의 `Library/` 는 거부 아님). `/Volumes/` 밖이면 확인 한 번. `/api/dirs` 의 절대경로 조회는 `/Volumes` 아래로만.
- 기본 시작 시 `PRAGMA quick_check` 는 db.py.

### scan.py
- **스캔 1단계 = 범위 전체 나열**(가벼움: 경로·크기·mtime·qhash) → gone/이어 붙임 판정 → 그다음 메타·썸네일·품질만 **폴더 단위**로 진행.
- 제외(어느 깊이든 항상): `_organizer`, `_삭제예정`, `_휴지통`, `.Trashes`, `.Spotlight-V100`, `.fseventsd`, `.DocumentRevisions-V100`, 숨김 폴더. **루트 바로 아래 `_` 로 시작하는 폴더**(`_albums`·`_family`·`_screenshots`·`_audio`·`_video` 등)는 시작 화면에 체크 해제 상태로 보이고 캡틴이 켤 수 있음. 연도 폴더 안 `_phone/` 은 포함.
- 파일: 사진 jpg/jpeg/heic/heif/png, 동영상 mov/mp4/m4v, raw dng/cr2/cr3/nef/arw, 동반 xmp/aae. `._*`·`.DS_Store` 무시.
- 재실행: rel_nfc 같으면 크기·mtime 으로 변경 판단. 새로 보인 파일이 사라진 행과 (size, qhash) **유일하게** 맞을 때만 이어 붙임, 여럿이면 새 항목 + 경고. 사라진 행 `gone=1`. **이어 붙임으로 연결된 항목은 결정·이름을 이어받지 않는다**(이름은 xmp 에 있으면 다시 읽힘).
- 동반 파일 묶기: **같은 폴더 안에서만**, 이름 비교는 대소문자 무시 + NFC.
  - 사이드카: `<파일명>.xmp`(osxphotos 기본) 또는 `<stem>.xmp`. 둘 다 있으면 둘 다 동반.
  - 라이브 MOV: ContentIdentifier 가 같으면 짝(우선). 없으면 같은 stem 이고 다른 짝이 없을 때만. HFS+ ` (1)` 접미 이름은 ContentIdentifier 로만 잇는다.
  - `.AAE`, 편집본(`IMG_E1234` · 접두 있는 `…_IMG_E1234` · osxphotos `<stem>_edited`, ` (tidy-N)` 접미는 떼고 비교 — F10), 같은 stem RAW+JPG 는 하나의 묶음(대표 = JPG/HEIC).
- 후보·중복 묶음은 **이번 세션 범위**(scope 에 든 폴더)의 행만.
- 동영상·RAW 단독 항목: 썸네일·품질·얼굴을 건너뛰고 자리표시 썸네일, 이유는 완전중복만.

### db.py
SQLite `_organizer/tidy.sqlite3`: 스레드별 연결, busy_timeout 5000, journal_mode=DELETE, synchronous=FULL, moves/xmp 쓰기 땐 fullfsync, 분석은 200장 단위 커밋. 백업: 시작 때 `PRAGMA quick_check` 통과 시에만 `tidy.sqlite3.bak1`→`.bak2` 순환 후 복사. 매니페스트만으로도 `undo-batch` 가 동작.

#### DB 스키마 전체 표
계획서는 스키마를 "요지"로만 적었다. 아래는 계획서에 있는 칸만 옮긴 것이며 타입·인덱스·추가 칸은 구현이 정한다(미확인 사항으로 §16 에도 적음).

| 테이블 | 칸 |
|---|---|
| `items` | id, rel, rel_nfc, folder, size, mtime, qhash, ext, kind, taken_at, w, h, orientation, rating, burst_id, content_id, has_xmp, xmp_ok, gone |
| `companions` | item_id, rel, role |
| `steps` | item_id, step, ver |
| `quality` | item_id, blur, bright, dark_clip, dhash, sha256, face_q, is_utility, labels(JSON) |
| `groups` | (kind: dup / similar / burst, best) — 컬럼 상세는 계획서에 없음 |
| `group_members` | 묶음 구성원(group 과 item 연결) |
| `reasons` | item_id, reason, score, detail |
| `decisions` | item_id(PK), state, at, **size, mtime** (결정 시 저장, 이동 직전 대조) |
| `faces` | id, item_id, box, det, emb, person_id, source(xmp / auto / manual), state(suggested / confirmed / rejected / unknown), cluster |
| `persons` | id, name(NFC) |
| `face_rejects` | (거절된 얼굴-인물 쌍, 칸 상세 없음) |
| `moves` | batch, item_id, src, dst, state(intent / done / undone), at |
| `xmp_batches` | (묶음 기록, `created` 파일 표시 포함) |
| `xmp_writes` | (이 묶음이 추가한 값 기록 — P4 되돌리기용) |
| `judgments` | item_id, verdict, reason, note, batch, at |

### meta.py
exiftool `-stay_open` 배치(촬영시각·GPS·Make/Model·BurstUUID·ContentIdentifier·Orientation·크기). exiftool 없으면 경고 + PIL EXIF 만(연사·라이브 ID 없음), 진행은 계속.

### thumbs.py
`_organizer/thumbs/<id%256>/<id>.jpg` 긴 변 1024 한 벌(EXIF 회전 반영, HEIC=pillow-heif, JPEG=draft). 320 은 요청 시 1024 에서 만든다. 디코딩 병렬: `concurrent.futures.ProcessPoolExecutor` 3개로 썸네일·품질 계산.

### applevision.py
Apple Vision(pyobjc): 분류 라벨·isUtility·얼굴 캡처 품질. 호출마다 `objc.autorelease_pool()`. **메인 작업 스레드에서 순차 실행**(pyobjc 스레드 안전 미확인). 라벨은 DB 에만.

### quality.py
흐림·밝기·dHash·완전중복 해시·비슷한/연사 묶음 계산(규칙은 §5).

### candidates.py
이유 생성(항목·묶음), 결정 3상태, 보호 대상 처리(P2). 파이프라인 규칙: 폴더 하나를 스캔→메타→썸네일→품질까지 끝내고 다음 폴더로(200장마다 커밋·후보 갱신). 후보 탭은 첫 폴더가 끝나면 열리고 계속 쌓인다. 얼굴은 모든 폴더 품질 단계 뒤. 완전중복은 해시 단계가 끝난 폴더들 사이에서 계속 갱신.

### xmp.py
읽기(인물·Regions·키워드·Rating·GPS) · 안전 쓰기(P4) — spike `xmp_sidecar.py` 기반.
- 사이드카 없으면 `<파일명>.<ext>.xmp` 로 새로 만든다(임시 파일 → `os.replace`). 예: `IMG_0001.HEIC` → `IMG_0001.HEIC.xmp`, `a.jpg` → `a.jpg.xmp`. 묶음 기록에 `created`. 새 사이드카는 다음 스캔에서 동반 파일로 묶인다.
- 기존 이름 없는 Region 은 건드리지 않는다. Regions 는 **Orientation 1 사진에만** 새로 쓰고, 그 외엔 `PersonInImage` 만(T4 에서 osxphotos 실물로 회전 규칙이 확인되면 그때 넓힘).
- 이름 붙이기는 "화면에 보이는(빼지 않은) 얼굴"만 보냄, 요청당 최대 60개.
- 쓰기·미리보기 대상에서 moves done 또는 gone 항목 제외(테스트).
- 테스트 대상: osxphotos 형식, `&` 이름, xpacket, 보존 검증.

### faces.py
InsightFace `buffalo_l`(SCRFD + ArcFace 512-d), onnxruntime CoreML EP, Python 3.14. 규칙은 §6.

### moves.py
이동·되돌리기·reconcile(P5). 이동 직전 재검증 전체 목록:
- ★5·xmp 파싱 실패 항목 재확인.
- 완전중복/연사 묶음 가드: 이미 `moves.state=done` 인 구성원도 "버림"으로 센다. **남는 구성원이 0 이면 거부.**
- 결정 때 저장한 (size, mtime) 대조 → 다르면 그 항목 결정을 미결정으로 되돌리고 이번 이동에서 뺀다.
- 각 묶음의 남는 구성원(keeper)을 `os.stat` 으로 존재·크기 확인, 실패면 **그 묶음 이동 전체 거부**.
- 볼륨(st_dev) 다르면 거부.
- 목적지 = `_삭제예정/<rel>`(상대경로 보존, 충돌 시 접미사). 상위 폴더 없으면 만든다(되돌리기도).
- 이동은 원본을 읽는 분석 작업이 도는 중에도 허용; 분석 작업은 `FileNotFoundError` 를 `gone=1` 로 처리(테스트).
- reconcile 표(moves.state=intent): src 만 있음 → intent 취소 · dst 만 있음 → done 처리 · 둘 다 있음 → 경고(아무것도 안 함) · 둘 다 없음 → 경고. done 인데 dst 없음 → "캡틴이 비움"으로 표시(오류 아님).
- 테스트: 대소문자 충돌, 묶음 접미사, 다른 볼륨 거부, 의도→완료, 묶음 전부 버림 거부.

### claude_judge.py
컨택트 시트 export(매니페스트) · 판정 import(검증). 규칙은 §7.

### jobs.py
단계별 백그라운드 작업 1개, 진행률·취소·이어하기.

### server.py
ThreadingHTTPServer + 정적 파일 + JSON API(§10). P8 적용. 사람 API 는 T4 함수 연결 자리만 먼저 두고 T4 에서 연결. 테스트: 토큰·Origin·Host·id 외 경로 거부.

### web/
`index.html` · `app.js` · `style.css`, 시스템 폰트 스택. 규칙은 §9.

## 5. 불필요 후보 규칙 (임계값 전부 config, 전부 "제안")

- **완전중복**: 크기 → 앞뒤 64KB → 전체 sha256. **스캔된 범위 안에서만** 판정(범위 밖 사본은 모름, 범위 밖에 대표를 두지 않음). 대표 순위(위가 우선, F2·F10 반영): ★5 > 별점 있음 > 정보 보유(xmp 에 PersonInImage·GPS·키워드 중 하나라도, 또는 라이브 MOV) > RAW·편집본·라이브 동반 수 > 정리된 폴더(`YYYYMMDD_이름/` 또는 `_phone/`) > `_albums` 아님 > 오래된 mtime > 경로 사전순(결정적). 나머지가 후보. 후보 쪽에만 정보(인물·GPS·키워드·RAW·편집본)가 있으면 이유 상세 `only` 목록 + 확인창 별도 줄. RAW·편집본이 딸린 사본은 일괄·제안대로 대상 아님.
- **`_휴지통`**: 어느 깊이든 항상 제외. 따라서 T10 픽스처 기대값은 "`_휴지통` 사본은 무시되고 정리 폴더 사본은 중복 후보 아님".
- **비슷한/연사**: 같은 폴더 + 촬영시각 60초 이내(제안) + dHash 해밍 ≤ 10(제안), 묶음 기준 사진(첫 장)과 비교(연쇄 금지), 묶음 최대 12장(제안). **촬영시각이 없으면 mtime 을 쓰지 않고** 같은 폴더 + dHash ≤ 6(제안)만. 연사 = 같은 폴더 + 같은 BurstUUID. 베스트 = 얼굴 캡처 품질·흐림·밝기 합산(제안), 나머지가 "비슷한 사진" 후보(묶음으로 보임). 비슷한/연사 묶음은 사진마다 결정하며 베스트에는 "제안" 표시만.
- **흐림**: 512px 라플라시안 분산 < 30(제안) 그리고 평균 밝기 ≥ 40(제안).
- **어두움**: 평균 밝기 < 25(제안) 그리고 암부 클립 > 0.5(제안).
- **스크린샷·문서**: Apple Vision 라벨 screenshot/document/printed_page/receipt 상위 + `isUtility`, 또는 카메라 Make 없음 + 화면 비율 + 파일명 패턴.
- **Claude 판단**: §7.
- 점수 = 이유별 0~1, 정렬 = 높은 순. "확실" 구간(제안: 흐림 < 10, 완전중복, 스크린샷 라벨 ≥ 0.8)은 점수 구간 표시용이다. **일괄 버튼 허용 범위는 완전중복과 스크린샷 라벨 ≥ 0.8 로만 제한**(흐림 < 10 은 "확실" 표시는 되지만 일괄 없음 — 실측 분포를 보기 전까지).
- `/api/candidates` 의 `sure` 파라미터는 "확실" 구간 필터.

## 6. 얼굴 규칙 (T4, 선택 단계)

- InsightFace `buffalo_l`(SCRFD + ArcFace 512-d), onnxruntime CoreML EP, Python 3.14. 검출 입력 = 1024 썸네일. 최소 얼굴 40px(제안), det ≥ 0.6(제안).
- **모델은 자동으로 받지 않음**: 사람 탭 "모델 받기" 버튼 옆에 원문 두 줄을 보인다 — "The pretrained models provided with this library are for non-commercial research only" / "For open-sourced face recognition models (e.g., buffalo_l package), please contact recognition-oss-pack@insightface.ai for licensing." 누르면 insightface 기본 다운로드 그대로 `.models.nosync/` 로(체크섬은 TODOS). 받은 뒤 얼굴 단계만 증분 실행.
- 견본: xmp Regions(Type=Face, Name NFC). MWG 좌표는 중심 기준(x,y = 중심) → 사각형 변환. 방향 보정은 T4 에서 osxphotos 실물 형식으로 확인(미확인) — **확인 전엔 Orientation 1 사진만 견본**. 사람 탭에 "회전된 사진 N장은 견본에서 제외" 한 줄. 검출 얼굴과 IoU 일대일 배정(탐욕, IoU ≥ 0.3), 짝 없으면 견본 안 만듦.
- 매칭: 최대 코사인 ≥ 0.45(제안) 이고 (인물 ≥ 2 명이면) 1·2위 차 ≥ 0.08(제안), 인물 1명이면 ≥ 0.50(제안) → `suggested`. 근거는 spike 소표본(8장) 추정 → 화면에 "제안 정확도: 아직 검증 안 됨" 표시.
- 남은 얼굴: DBSCAN(cosine, eps 0.5, min_samples 3)(제안). 노이즈 = "모르는 얼굴". (얼굴 수 > 30,000 분할은 TODOS — 이번 범위 밖.)
- 이름 붙이기: 묶음 그리드는 **중심에서 먼 얼굴부터** 보여 줌, 얼굴별 빼기, 이름 입력 Enter 는 **정확히 일치할 때만** 기존 인물에 합침(아니면 새 인물 확인 1줄). "나머지 맞음" 일괄 없음.
- 절단선: 06:15 까지 안 되면 사람 탭은 "기존 이름 보기"만 남기고 얼굴 쓰기 경로는 끈다(§13 작업 순서·§12.2 시간표).

## 7. Claude 판단 경로 (T8, 스킬 세션)

- 근거: API 키 없음, `claude -p` 는 사용자 훅을 물려받아 느리고(146초) 기록을 오염 → 배제.
- `python -m phototidy judge-export --root <루트> [--reason ...] [--limit N]` → `_organizer/judge/<batch>/sheet-NN.jpg`(4×4, 칸 번호, 칸당 긴 변 ~480) + `manifest.json`(batch, sheet, n → item_id, qhash).
- **대상(이유 기준만)**: 스크린샷 라벨 0.3~0.8 · 흐림 점수 10~30 · 어두움 경계. (화면에서 항목을 표시하는 기능은 없음.)
- 스킬이 시트를 Read → `verdicts.json`(`[{sheet, n, verdict: keep|junk|unsure, reason: screenshot|document|receipt|meme|accidental|blurry|dark|duplicate|other, note}]`) → `judge-import` 가 스키마·매니페스트·qhash 일치 검증 후 `judgments` + 이유 "Claude 판단"으로. 어긋나면 그 항목 거부.
- 스킬 설치는 README 한 줄(`ln -s <워크트리>/skills/photo-tidy ~/.claude/skills/photo-tidy`) — 캡틴이 실행. P7 적용(계정 검사는 지시문 수준임을 README 에 한 줄).
- 앱엔 전송 버튼 없음. 이유 목록이 비었을 때 화면 문구는 §9.2.

## 8. 아침 흐름·성능 규칙 요약

- 폴더 단위 파이프라인(§4 candidates).
- 시작 화면 기본 범위 = 아무것도 체크 안 됨.
- 분석 순서: 범위 전체 나열 → (폴더마다) 메타 → 썸네일 → 품질·장면 → 후보 갱신 → (전 폴더 끝나면) 얼굴.
- 진행률은 화면 위 고정 띠, 1초 폴링.

## 9. 화면·상호작용 (정본)

### 9.1 탭·시각
- 탭 4개: **시작**(루트·범위·점검·분석 시작) · **정리 후보** · **사람** · **기록**(이동 묶음·xmp 묶음 되돌리기, reconcile 경고, xmp 충돌 목록, 되돌린 이동 — 결정이 미결정으로 바뀐 항목 표시). 진행률은 화면 위 고정 띠(어느 탭에서나).
- 구현 순서: 시작·진행 → 정리 후보 → 사람 → 기록(T7a 시작·후보·기록, T7b 사람).
- 시각: ux-direction §1~2(라이트테이블, 중립 회색, 강조색 `#1F4E79` 하나는 눌리는 것에만, 이모지·알약칩·색 동그라미 없음, 시스템 폰트). **버림 표시 = 디밍(어둡게) + 글자 "버림"**(accent 색 아님, 글자 뒤 반투명 면, 대비 4.5:1). 선택 테두리만 accent. 다크 모드 없음.

### 9.2 상호작용
- **사진 클릭 = 선택**(초점 테두리). 크게 보기 = 스페이스 또는 더블클릭. 결정은 선택한 사진에서 `x` 버림 · `s` 남김 · `u` 미결정, 또는 사진 아래 작은 글자 버튼 [버림][남김]. 이동 j/k·방향키. 한글 입력 중(`isComposing`) 단축키 끔.
- 모든 탭에서 같은 극성(버튼·키가 같은 뜻).
- 결정은 항목 하나에 하나. 바구니 장수는 항목 기준.
- 일괄 규칙(최종): 완전중복 묶음 머리에 "제안대로"(베스트 외 미결정을 버림으로) 버튼 — **완전중복에만**. 비슷한/연사는 사진마다 결정. 페이지(60장) 머리에 그 페이지 점수 범위. "이 페이지 미결정 → 버림"은 완전중복·스크린샷 라벨 ≥ 0.8 페이지에만. 이름 붙은 얼굴·xmp 정보 있는 사진은 일괄에서 빠짐.
- 바구니 줄(화면 아래 고정): "버림 N장 · X GB  [옮기기]". 확인창: 장수·용량·함께 옮겨지는 파일 수·이름 붙은 얼굴 있는 사진 수·제외된 보호 사진 수·**편집본 포함 N**(`edited_count`)·"이 사본에만 인물/위치 정보" 별도 줄(`info_only_here_count`). 옮긴 직후 "되돌리기" 링크.
- 결정 저장은 화면에 먼저 반영(낙관적), 실패만 알림.
- 사람 탭(모델 없음): 기존 xmp 인물 목록·장수 + "모델 받기"(+ 라이선스 원문 두 줄). 모델 있음: [제안 확인] [이름 없는 묶음] [모르는 얼굴] 보기, xmp 기록 전 인물별 장수 요약("제안 확인 N · 묶음 이름 N" 분리 표시). "회전된 사진 N장은 견본에서 제외" 한 줄. "제안 정확도: 아직 검증 안 됨" 표시.
- Claude 판단 이유가 비었을 때: "Claude Code 에서 /photo-tidy 로 판단을 받을 수 있어요" 한 줄.
- 진행 갱신 = 1초 폴링.

## 10. API 전체 표 (요청·응답은 JSON, 헤더 `X-Token`; T7 이 목으로 먼저 시작 가능)

| 경로 | 요청 | 응답 / 비고 |
|---|---|---|
| `GET /api/state` | — | {root, scope[], preflight{fs, writable, warnings[]}, job{step, done, total, running, error}, counts{items, candidates, decided_drop, faces, persons}, model_ready} |
| `GET /api/dirs?path=` | path = 루트 기준 상대 또는 절대(시작 전만, `/Volumes` 아래만) | 하위 폴더 목록(루트 고정 후엔 상대만) |
| `POST /api/root` | {path} | preflight 결과, 루트 고정(§4 preflight 루트 거부 규칙 적용) |
| `POST /api/scope` | {include: [rel...]} | 범위 설정 |
| `POST /api/analyze` | {steps?} | 분석 시작 |
| `POST /api/cancel` | — | 취소 |
| `GET /api/candidates?reason=&page=&sure=` | 쿼리 | {reasons:[{reason,count}], page, pages, score_range, items:[{id, thumb, rel, reasons:[{reason,score,detail}], decision, protected, group_id}]} (페이지 60장) |
| `GET /api/groups/<id>` | — | {kind, best, members:[...]} |
| `POST /api/decide` | {ids:[], state} | 결정 저장(결정 시 size·mtime 도 저장) |
| `POST /api/decide-group` | {group_id} | "제안대로". **kind 가 dup 가 아니면 400** |
| `GET /api/basket` | — | {count, bytes, companions, named_faces, protected_skipped, **confirm_token, edited_count, info_only_here_count**} |
| `POST /api/move` | {confirm_token} (basket 응답의 토큰) | {batch, moved, skipped[]} |
| `POST /api/undo-move` | {batch} | 되돌리기(결정은 미결정으로) |
| `GET /api/history` | — | {moves:[...], xmp:[...], reconcile:[...]} (기록 탭: xmp 충돌 목록·되돌린 이동 표시에 필요한 정보 포함 — 필드 상세는 계획서에 없음) |
| `GET /thumb/<id>?s=1024\|320` | — | 썸네일 |
| `GET /photo/<id>` | — | 원본 축소 표시용, 긴 변 2048 |
| `GET /api/people` | — | {persons:[{id,name,count,source}], clusters:[{id,size,faces:[{face_id,thumb_crop}]}], suggestions:[...], unknown_count} |
| `POST /api/model/download` | — | 모델 받기 |
| `POST /api/person` | {name} | 새 인물 |
| `POST /api/faces/assign` | {face_ids, person_id} | 요청당 face_ids 최대 60(화면에 보이는·빼지 않은 얼굴만) |
| `POST /api/faces/reject` | {face_ids, person_id} | 거절은 DB 에만 |
| `POST /api/faces/remove` | {face_ids} | 묶음에서 빼기 |
| `GET /face/<face_id>` | — | 얼굴 크롭 |
| `GET /api/xmp/preview` | — | 인물별 장수 (moves done·gone 항목 제외) |
| `POST /api/xmp/write` | — | {batch, written, conflicts[]} (moves done·gone 항목 제외) |
| `POST /api/xmp/undo` | {batch} | 이 묶음이 추가한 값만 제거 |

## 11. 작업 순서 (§13 최종)

의존 표(옛 §7 표의 의존 열)는 폐기하고 아래 순서를 따른다.

**T1 → (T2·T3·T5 병렬, T8 은 T2 뒤) → T6 → T7a → T9a → T10a → T4 → T7b → T10b → T9b**

| id | 작업 | 담당(계획서) |
|---|---|---|
| T1 | 기반: **먼저 `uv venv -p 3.14 .venv.nosync` 에 requirements 전체 설치·import 실측**(실패 시 insightface 대신 onnx 2개 직접 호출로 전환 기록) · `.gitignore`(`.venv.nosync/`·`.models.nosync/`) · config·preflight·scan·db·`__main__` · 테스트 픽스처(conftest) | sonnet |
| T2 | meta·thumbs·applevision·quality·candidates(결정 3상태·이유) + 테스트 | sonnet |
| T3 | xmp 읽기·안전쓰기·묶음 되돌리기 + 테스트 | sonnet |
| T5 | moves(P5 전부)·reconcile + 테스트 | opus |
| T6 | jobs·server(P8)·API(사람 API 는 T4 함수 연결 자리만) + 테스트 | sonnet |
| T7a | web/ 시작·후보·기록 화면(T1 끝나면 API 목으로 시작, T6 뒤 실제 연결) | opus |
| T9a | `하드사진정리.command` · README 맨 위 실행 경로 | sonnet |
| T10a | 통합 1: 시작→분석→후보→이동→되돌리기, hdiutil HFS+ 이미지 | opus |
| T4 | faces(모델 다운로드 버튼 경로, 견본·매칭·DBSCAN) + 사람 API 연결 + 테스트(공개 샘플, 모델은 spike 사본) | opus |
| T7b | web/ 사람 화면(T4 뒤) | opus |
| T10b | 통합 2: 얼굴·xmp | opus |
| T9b | README 나머지(설치·다운로드 목록·라이선스·미러 주의·osxphotos 재export 주의·스킬 계정 검사는 지시문 수준·'보류한 것') · DESIGN·TODOS · `skills/photo-tidy/SKILL.md` | sonnet |
| T8 | claude_judge export/import + 테스트(T2 뒤 병렬, 남는 시간에) | sonnet |

절단선·시간표(§12.2): 반드시 = 시작·점검 · 분석(스캔~품질) · 정리 후보 · 이동/되돌리기 · 기존 xmp 인물 목록(읽기) — 03:30 까지 T1·T2·T3·T5·T6 통과, 04:30 까지 T7a. 다음 = 얼굴(T4)·사람 화면(T7b)·xmp 쓰기 — 06:15 까지 안 되면 사람 탭은 "기존 이름 보기"만 남기고 얼굴 쓰기 경로는 끔. T8·T9 일부는 T2 뒤 병렬, 남는 시간에.

설치(§8): `requirements.txt` 버전 고정 — pillow, pillow-heif, numpy, scikit-learn, onnxruntime, insightface(설치 실측 결과에 따라), pyobjc-framework-Vision, pyobjc-framework-Quartz, pytest. 오늘 밤 워크트리에 `.venv.nosync` 를 만들어 검증해 둔다. CoreML 컴파일 캐시: onnxruntime 이 provider 옵션 `ModelCacheDirectory` 를 지원하면 `.models.nosync/coreml-cache`(미확인, T4 에서 확인).

## 12. 테스트 목록

- T1: 설치·import 실측, conftest 합성 픽스처.
- T2: 메타·썸네일·품질·후보 이유·결정 3상태.
- T3: osxphotos 형식 xmp 읽기, `&` 이름, xpacket 유지, 보존 검증, 추가 값만 제거 되돌리기, 새 사이드카 생성·이동 되돌리기, moves done·gone 항목은 쓰기·미리보기 제외.
- T5: 대소문자 충돌, 묶음 접미사, 다른 볼륨 거부, 의도→완료, 묶음 전부 버림 거부(done 구성원 포함 집계), (size, mtime) 불일치 시 미결정 복귀·이동 제외, keeper `os.stat` 실패 시 묶음 전체 거부, reconcile 표 각 경우, 분석 작업의 `FileNotFoundError` → `gone=1`.
- T6: 토큰·Origin·Host·id 외 경로 거부, `/api/decide-group` kind≠dup 400.
- T4: 공개 샘플 얼굴, 모델은 spike 사본.
- T8: export 매니페스트·시트, import 스키마·qhash 검증·어긋난 항목 거부.
- T10a: hdiutil HFS+ 이미지에 합성 "사진" 트리(연도·`_phone`·`_휴지통`·`_albums`, osxphotos 형식 xmp+Regions 견본, 라이브 짝·` (1)`, 연사, 완전중복(정리 폴더 vs `_휴지통` — 기대값: `_휴지통` 사본 무시, 정리 폴더 사본은 중복 후보 아님), 스크린샷풍, 흐림·어둠, 공개 얼굴) → serve → API 전 과정(시작→분석→후보→이동→되돌리기) + browse 스크린샷.
- T10b: 얼굴·xmp 전 과정.
- 화면: browse 스크린샷(시작·후보·사람·기록, 빈 상태·모델 없음 포함) — `~/.claude/harness/test.md` 기준.
- 사용자 사진은 쓰지 않는다(공개 얼굴 샘플·합성만).

## 13. 결정 필요 (README '캡틴이 정할 것' 후보)

1. InsightFace 가중치("non-commercial research only")를 개인 사진 정리에, 회사 맥(Pro)에서 써도 되나 — 개인 정리가 'non-commercial research' 에 드는지 근거 없음 — 캡틴 판단. (앱은 버튼 누를 때만 받음.)
2. Pro=회사 맥·개인 사진 iCloud 연결 금지 규칙을 brain 에 기록할까 — 제안: 기록(brain 쓰기는 캡틴 확인 후).

## 14. 덮어써진 본문 (옛 문장 — 따르지 않음)

P4 "묶음 되돌리기 = 백업 복원" · §5.5 옛 대표 순위 · §6.2 "제안대로" 비슷한/연사 적용 · §5.7 "캡틴이 표시한 항목" · §5.3 옛 재실행 문단 · §7 표 의존 열 · §6.1 "지난 기록 요약 숫자" · §6.1 버림 표시 흐림 · §2-3 "품질 단계가 끝나면 열림"(→ 첫 폴더 처리 후) · §5.5 흐림 < 10 일괄 버튼 · §12.1 기준 이전의 "단계 전체 선행" 순서.

## 15. 해소한 모순 (기록)

- 일괄 버튼 범위: P1·§5.5 의 "확실 구간 일괄"(흐림 < 10 포함) ↔ §12.6(완전중복·스크린샷 ≥ 0.8 만) → §12.6 채택.
- xmp 되돌리기: P4 백업 복원 ↔ §12.5 추가 값 제거 → §12.5 채택. 단 쓰기 전 사이드카 백업 복사 자체는 유지(P4, §12 이 폐기하지 않음).
- 후보 탭 열리는 시점: §2 "품질 단계 끝나면" ↔ §12.1 "첫 폴더 끝나면" → §12.1.
- 비슷한 사진 시각 기준: §5.5 ↔ §12.1(촬영시각 없으면 mtime 금지, dHash ≤ 6) → §12.1.
- judge 대상: §5.7 ↔ §12.7 → §12.7.
- 작업 순서·T7 분할: §7 표 ↔ §12.2 ↔ §13 → §13.

## 16. 해소 못 한 모순

없음. 단 계획서가 **명시하지 않아** 구현이 정해야 하는 칸(모순은 아님):
- DB 스키마의 컬럼 타입·인덱스, `groups`/`face_rejects`/`xmp_batches`/`xmp_writes` 의 상세 칸.
- `GET /api/history`·`/api/people` 의 하위 필드 상세(계획서 §6.3 요지 이상은 없음).
- `protected`(★5·파싱 실패) 항목에 `POST /api/decide` 가 들어올 때의 처리(P2 는 "후보에서 제외"라고만 함).
- P4 의 쓰기 전 백업 복사가 되돌리기에 쓰이지 않게 된 뒤의 용도(감사·수동 복구용 추정).
