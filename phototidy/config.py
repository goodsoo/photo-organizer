"""확장자 · 제외 규칙 · 임계값 상수 전부 (plan §5.3 · §5.5 · §5.6 · §12 · §13).

코드 곳곳에 숫자를 박지 말고 여기서 읽는다. 임계값은 전부 '제안' 값이며 실측 전엔 미검증.
"""
from __future__ import annotations

# ---------------------------------------------------------------- 이름·위치
ORGANIZER_DIRNAME = "_organizer"        # <루트>/_organizer/ : DB·썸네일·LOCK·xmp 백업 (P6)
TRASH_DIRNAME = "_삭제예정"              # 이동 목적지 (P5)
DB_FILENAME = "tidy.sqlite3"
LOCK_FILENAME = "LOCK"

# ---------------------------------------------------------------- 확장자 (소문자, 점 포함)
PHOTO_EXTS = frozenset({".jpg", ".jpeg", ".heic", ".heif", ".png"})
VIDEO_EXTS = frozenset({".mov", ".mp4", ".m4v"})
RAW_EXTS = frozenset({".dng", ".cr2", ".cr3", ".nef", ".arw"})
XMP_EXT = ".xmp"
AAE_EXT = ".aae"
SIDECAR_EXTS = frozenset({XMP_EXT, AAE_EXT})
LIVE_VIDEO_EXTS = frozenset({".mov"})   # 라이브 포토 짝은 MOV 만
# 같은 stem 에 사진이 여럿일 때 대표 순위 (앞일수록 우선)
PHOTO_REP_ORDER = (".heic", ".heif", ".jpg", ".jpeg", ".png")

# ---------------------------------------------------------------- 제외 규칙 (§5.3)
# 어느 깊이든 제외하는 폴더 이름 (NFC + 소문자 비교)
EXCLUDE_DIR_NAMES = frozenset({
    "_organizer", "_삭제예정", "_휴지통",
    ".trashes", ".spotlight-v100", ".fseventsd", ".documentrevisions-v100",
})
# 숨김 폴더(점으로 시작)도 제외. 루트 바로 아래 '_' 시작 폴더는 기본 제외(캡틴이 켤 수 있음).
HIDDEN_PREFIX = "."
ROOT_UNDERSCORE_DEFAULT_OFF = True
IGNORE_FILE_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
IGNORE_FILE_PREFIXES = ("._",)          # AppleDouble

# 동반 파일 묶기 (§5.4)
# 편집본 stem -> 원본 stem (F10: 대소문자 무시)
#   osxphotos 기본 편집본 접미  `20250503_142209_IMG_1234_edited` -> `20250503_142209_IMG_1234`  (base)
#   사진 앱 편집본(접두 허용)   `20250503_142209_IMG_E1234` / `IMG_E1234` -> `..IMG_1234`       (head+pre+num)
EDIT_STEM_RE = (r"^(?:(?P<base>.+)_edited"
                r"|(?P<head>.*?)(?P<pre>[A-Za-z]+_)E(?P<num>\d+))$")
TIDY_SUFFIX_RE = r"^(?P<core>.*?)(?P<suf> \(tidy-\d+\))$"   # 이동·되돌리기 충돌 접미사(MOVE_SUFFIX_FMT) — 편집본 짝 비교 전 뗀다
DUP_SUFFIX_RE = r"^.*\s\(\d+\)$"                       # "IMG_1 (1)" : 라이브 짝을 stem 으로 안 지음

# ---------------------------------------------------------------- 지문
QHASH_BYTES = 64 * 1024                 # 앞·뒤 각 64KB (blake2b)

# ---------------------------------------------------------------- DB (§5.1 db · §12.3)
SCHEMA_VERSION = 1
DB_BUSY_TIMEOUT_MS = 5000
COMMIT_EVERY = 200                      # 분석은 200장 단위 커밋
DB_BACKUP_KEEP = 2                      # .bak1 .bak2

# ---------------------------------------------------------------- 루트 점검 (§12.7)
REJECT_PATH_PARTS = ("Mobile Documents", "CloudDocs")   # 경로 구성요소에 있으면 거부
REJECT_SUFFIXES = (".photoslibrary",)                   # 구성요소 접미
HOME_LIBRARY_REJECT = True                              # ~/Library 아래만 거부 (다른 곳의 Library 는 허용)
VOLUMES_PREFIX = "/Volumes"
FS_ABORT = frozenset({"ntfs"})                          # 이 파일시스템이면 중단
FS_WARN = frozenset({"exfat", "msdos"})                 # 경고
FS_PREFERRED = frozenset({"hfs", "apfs"})
FREE_WARN_BYTES = 5 * 1024 ** 3
FREE_MIN_BYTES = 200 * 1024 ** 2                        # 분석 중 폴더마다 확인, 이 미만이면 분석을 멈춤(jobs._check_free_space)
NESTED_SCAN_DEPTH = 3                                   # 자손 쪽 _organizer 탐색 깊이

# ---------------------------------------------------------------- 썸네일·디코딩 (§5.1 §12.1)
THUMB_LONG_EDGE = 1024
THUMB_SMALL_EDGE = 320
DECODE_WORKERS = 3

# ---------------------------------------------------------------- 불필요 후보 (§5.5 §12)
BLUR_VAR_MAX = 30.0                     # 512px 라플라시안 분산 <
BLUR_MIN_BRIGHT = 40.0                  # 그리고 평균 밝기 >=
BLUR_SURE_VAR = 10.0                    # "확실" 구간
DARK_BRIGHT_MAX = 25.0
DARK_CLIP_MIN = 0.5
SIMILAR_SECONDS = 60
SIMILAR_DHASH_MAX = 10
SIMILAR_DHASH_NO_TIME = 6               # 촬영시각 없으면 (§12.1)
GROUP_MAX = 12
SCREENSHOT_LABELS = ("screenshot", "document", "printed_page", "receipt")
SCREENSHOT_SURE = 0.8
JUDGE_SCREENSHOT_RANGE = (0.3, 0.8)     # judge-export 대상 (§12.7)
JUDGE_BLUR_RANGE = (10.0, 30.0)

# ---------------------------------------------------------------- 얼굴 (§5.6 §12.5)
FACE_MIN_PX = 40
FACE_DET_MIN = 0.6
FACE_MATCH_MIN = 0.45
FACE_MATCH_MARGIN = 0.08
FACE_MATCH_SINGLE_MIN = 0.50            # 인물이 1명일 때
FACE_IOU_MIN = 0.3
DBSCAN_EPS = 0.5
DBSCAN_MIN_SAMPLES = 3
DBSCAN_MAX_FACES = 30000                # 넘으면 폴더 단위 분할 (TODOS)
XMP_WRITE_MAX_FACES = 60

# ---------------------------------------------------------------- T5: 이동·되돌리기 (P5 · §4 moves)
MOVE_BATCHES_DIRNAME = ".batches"       # _삭제예정/.batches/<batch>.json 매니페스트
MOVE_GUARD_GROUP_KINDS = ("dup", "burst")   # 남는 구성원 0 이면 거부하는 묶음 종류 (완전중복·연사)
MOVE_SUFFIX_FMT = " (tidy-{n})"         # 목적지(또는 되돌리기 원위치) 충돌 시 묶음 전체에 붙는 접미사
MOVE_SUFFIX_FIRST = 2
MOVE_SUFFIX_MAX = 999
MOVE_RENAME_EXCL = 0x00000004           # macOS <stdio.h> RENAME_EXCL (renamex_np)
MOVE_PROTECT_RATING = 5                 # ★5 = 보호 (P2)
BASKET_TOKEN_KEEP = 20                  # meta 에 보관하는 바구니 토큰 수

# ---------------------------------------------------------------- T2: meta · thumbs · quality · candidates
# 단계 버전: steps 테이블의 ver 가 이 값과 같으면 재실행 때 건너뜀 (올리면 다시 계산)
STEP_META = "meta"
STEP_THUMB = "thumb"
STEP_QUALITY = "quality"
STEP_VISION = "vision"
STEP_VERSIONS = {STEP_META: 1, STEP_THUMB: 1, STEP_QUALITY: 1, STEP_VISION: 1}

EXIFTOOL_BATCH = 64                     # exiftool 한 번에 넘기는 파일 수
EXIF_TAGS = ("DateTimeOriginal", "CreateDate", "OffsetTimeOriginal", "OffsetTime",
             "GPSLatitude", "GPSLongitude", "Make", "Model", "BurstUUID",
             "ContentIdentifier", "Orientation", "ImageWidth", "ImageHeight")
THUMB_JPEG_QUALITY = 85
QUALITY_GRAY_EDGE = 512                 # 흐림·밝기 계산용 회색 이미지 긴 변
DARK_PIXEL_MAX = 8                      # 암부 클립 = 이 값 이하 픽셀 비율
DHASH_BITS = 64
VISION_TOP_LABELS = 8                   # labels JSON 에 남기는 상위 라벨 수

# 베스트 고르기 (제안): 얼굴 품질·선명도·밝기 가중 합
BEST_W_FACE = 0.5
BEST_W_SHARP = 0.35
BEST_W_BRIGHT = 0.15
BEST_SHARP_REF = 300.0                  # 라플라시안 분산이 이 값 이상이면 선명도 만점
BEST_BRIGHT_MID = 120.0

# 스크린샷 휴리스틱(Vision 없을 때): Make 없음 + 화면 비율 + 파일명 패턴
SCREENSHOT_NAME_RE = r"(screenshot|screen[ _-]?shot|스크린\s?샷|화면\s?캡처|캡처|^img_\d+\.png$)"
SCREENSHOT_MIN_LABEL = 0.3              # 라벨 점수가 이 이상일 때만 이유로
SCREENSHOT_LABEL_ALONE = 0.5            # isUtility 가 아니어도 이 이상이면 이유
SCREENSHOT_HEURISTIC_SCORE = 0.5
SCREEN_ASPECTS = (19.5 / 9, 2.0, 16 / 9, 4 / 3, 3 / 2, 2.16)   # 세로/가로(긴변/짧은변) 근사
SCREEN_ASPECT_TOL = 0.06

# 정리된 폴더 (대표 순위): YYYYMMDD_이름/ 또는 _phone/
CLEAN_FOLDER_RE = r"^\d{8}_.+"
PHONE_FOLDER = "_phone"
ALBUMS_FOLDER = "_albums"

CANDIDATE_PAGE = 60
CANDIDATE_REASONS = ("dup", "similar", "burst", "blurry", "dark", "screenshot", "claude")
GENERATED_REASONS = ("dup", "similar", "burst", "blurry", "dark", "screenshot")   # rebuild 가 다시 만드는 것 (claude 는 T8)
PROTECT_RATING = 5

# ---------------------------------------------------------------- T4: 얼굴 (faces.py · §6)
STEP_FACES = "faces"
STEP_VERSIONS[STEP_FACES] = 1
MODELS_DIRNAME = ".models.nosync"       # 워크트리(app_root) 안. insightface root 형식: <여기>/models/buffalo_l/*.onnx
FACE_MODEL_NAME = "buffalo_l"
FACE_MODEL_FILES = ("det_10g.onnx", "w600k_r50.onnx")   # 검출·인식 (있어야 model_ready)
FACE_COREML_CACHE = "coreml-cache"      # <MODELS_DIRNAME>/coreml-cache (onnxruntime ModelCacheDirectory)
FACE_DET_SIZE = 640
FACE_CROP_EDGE = 160                    # /face/<id> 크롭 긴 변
FACE_CROP_PAD = 0.25                    # 크롭 여백(박스 크기 대비)
FACE_SUGGEST_PAGE_MAX = 500             # people_summary 제안 목록 상한

# ---------------------------------------------------------------- T8: Claude 판단 (judge-export / judge-import)
JUDGE_DARK_BORDER_BRIGHT = (25.0, 40.0)  # 어두움 "경계": 평균 밝기 범위 (이유가 안 붙은 근접 사진)
JUDGE_DARK_BORDER_CLIP_MIN = 0.3         # … 그리고 암부 클립 >
JUDGE_DARK_REASON_SCORE_MAX = 0.5        # 어두움 이유가 붙었어도 점수가 이 미만이면 경계로 본다
JUDGE_SHEET_COLS = 4
JUDGE_SHEET_ROWS = 4
JUDGE_CELL_EDGE = 480                    # 칸 안 이미지 긴 변
JUDGE_CELL_PAD = 8
JUDGE_SCORE_JUNK = 0.9                   # junk 판정 -> reasons 'claude' 점수
JUDGE_VERDICTS = ("keep", "junk", "unsure")
JUDGE_REASONS = ("screenshot", "document", "receipt", "meme", "accidental", "blurry", "dark", "duplicate", "other")
JUDGE_NOTE_MAX = 200

# ---------------------------------------------------------------- F4: 리뷰 후속
DARK_VERY_BRIGHT_MAX = 15.0              # 평균 밝기가 이 미만이면 암부 클립 비율과 무관하게 어두움 후보
LAST_ROOT_STATE_DIR = ".state.nosync"    # 워크트리(app_root) 안 — 마지막 루트 경로만(개인 데이터 아님)
LAST_ROOT_FILE = "last_root.json"
RECONCILE_MTIME_TOL_NS = 2_000_000_000   # 같은 크기 + mtime 이 이 안이면 같은 파일로 본다(FAT·exFAT 2초 해상도)

# ---------------------------------------------------------------- F6: QA 지적 수정
FREE_BLOCK_BYTES = 50 * 1024 ** 2        # 이 미만이면 시작 불가(그 위는 경고만)
THUMB_EST_BYTES = 200_000                # 사진 한 장당 썸네일 예상 용량(1024px JPEG, 추정치)
MOVE_SKIP_SHOW = 20                      # 옮기기 결과에 보여 줄 건너뜀 파일명 최대 개수
CONFIRM_THUMBS = 24                      # 옮기기 확인창 썸네일 최대 장수

# F14: 이어 붙임(폴더 이름 변경 등)에서 확정 인물을 내린 제안의 faces.source — match_faces 가 지우지 않는다
FACE_SOURCE_CARRIED = "carried"
