# phototidy 설치 실측 (T1, 2026-12-29)

## 결과: 전부 성공 — insightface 를 빼지 않아도 됨

- 환경: macOS arm64(Darwin 27.3), `uv 0.12.5`, 만든 명령 `uv venv -p 3.14 .venv.nosync` -> CPython 3.14.7 (`/opt/homebrew/opt/python@3.14`).
- 설치: `uv pip install --python .venv.nosync/bin/python -r requirements.txt` — 37개 패키지, 컴파일 없이 휠로 설치.
- 설치 시간: **실측 0.7초 (uv 캐시가 이미 있던 상태)**. 캐시 없는 첫 설치 시간은 미측정(네트워크 의존, 수십 초~수 분 추정).
- import 확인: `import insightface, onnxruntime, Vision, Quartz, pillow_heif, sklearn` 모두 통과, `from insightface.app import FaceAnalysis` 도 통과.
- onnxruntime providers: `CoreMLExecutionProvider, AzureExecutionProvider, CPUExecutionProvider` (CoreML EP 사용 가능).
- 모델 가중치(buffalo_l)는 설치에 포함되지 않음 — 사람 탭의 "모델 받기"에서 별도 다운로드(T4).

## 고정 버전 (`requirements.txt`)

| 패키지 | 버전 |
|---|---|
| pillow | 13.0.0 |
| pillow-heif | 1.9.0 |
| numpy | 2.6.0 |
| scikit-learn | 1.10.0 |
| onnxruntime | 1.32.0 |
| insightface | 2.2 |
| pyobjc-framework-Vision | 13.1 |
| pyobjc-framework-Quartz | 13.1 |
| pytest | 9.2.0 |

간접 의존(자동 설치, 고정 안 함): opencv-python 5.1.0.95, scipy 1.18.1, scikit-image 0.26.0, onnx 1.24.0, pyobjc-core / -Cocoa / -CoreML 13.1 등.
재현성을 더 높이려면 `uv pip freeze` 결과를 `requirements.lock` 으로 따로 보관(미실시).

## 기존 테스트

`.venv.nosync` 로 `test_organize.py` + `test_review_similar.py` 54개 통과(기존 파일 무수정).

## 참고

- Python 3.15 에서는 onnxruntime 1.32.0 휠이 없음(tech-spike) -> 반드시 3.14.
- `.venv.nosync/`, `.models.nosync/`, `_organizer/` 는 `.gitignore` 에 추가함(`_삭제예정/` 은 기존 줄).
