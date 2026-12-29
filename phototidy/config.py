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
EDIT_STEM_RE = r"^(?P<pre>[A-Za-z]+_)E(?P<num>\d+)$"   # IMG_E1234 -> IMG_1234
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
FREE_MIN_BYTES = 500 * 1024 ** 2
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
