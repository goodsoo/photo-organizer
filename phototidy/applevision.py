"""Apple Vision(pyobjc): 장면 분류 라벨 · 미적 점수(isUtility) · 얼굴 캡처 품질 최대값.

- 호출마다 `objc.autorelease_pool()`. pyobjc 스레드 안전 미확인 → **메인 작업 스레드에서 순차 호출**만.
- 요청 하나가 실패해도 나머지는 계속, 전부 실패하거나 macOS 가 아니면 None (분석은 계속).
- 프로토타입: archive research/spike-proto/apple_vision.py (computeDistance 는 쓰지 않음 — pyobjc 13.1 에서 값이 안 나옴)
"""
from __future__ import annotations

from . import config

try:
    import objc
    import Vision
    from Foundation import NSURL
    _OK = True
except Exception:                                           # noqa: BLE001 — macOS 가 아니거나 pyobjc 없음
    _OK = False


def available() -> bool:
    return _OK


def analyze(path: str) -> dict | None:
    """-> {"labels": {id: conf}(상위 + 스크린샷류), "screenshot_score", "is_utility", "aesthetics", "face_q"} 또는 None."""
    if not _OK:
        return None
    try:
        with objc.autorelease_pool():
            url = NSURL.fileURLWithPath_(path)
            handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, None)
            out: dict = {"labels": None, "screenshot_score": None, "is_utility": None,
                         "aesthetics": None, "face_q": None}
            got = False

            def perform(req) -> bool:
                try:
                    ok, _err = handler.performRequests_error_([req], None)
                    return bool(ok)
                except Exception:                           # noqa: BLE001
                    return False

            r = Vision.VNClassifyImageRequest.alloc().init()
            if perform(r):
                obs = sorted(r.results() or [], key=lambda o: -o.confidence())
                labels = {str(o.identifier()): round(float(o.confidence()), 3)
                          for o in obs[:config.VISION_TOP_LABELS]}
                allmap = {str(o.identifier()): float(o.confidence()) for o in obs}
                for k in config.SCREENSHOT_LABELS:
                    if k in allmap:
                        labels[k] = round(allmap[k], 3)
                out["labels"] = labels
                out["screenshot_score"] = max((labels.get(k, 0.0) for k in config.SCREENSHOT_LABELS), default=0.0)
                got = True
            cls = getattr(Vision, "VNCalculateImageAestheticsScoresRequest", None)
            if cls is not None:
                a = cls.alloc().init()
                if perform(a) and a.results():
                    o = a.results()[0]
                    out["is_utility"] = bool(o.isUtility())
                    out["aesthetics"] = round(float(o.overallScore()), 3)
                    got = True
            q = Vision.VNDetectFaceCaptureQualityRequest.alloc().init()
            if perform(q):
                vals = [float(f.faceCaptureQuality()) for f in (q.results() or [])
                        if f.faceCaptureQuality() is not None]
                out["face_q"] = round(max(vals), 3) if vals else None
                got = True
            return out if got else None
    except Exception:                                       # noqa: BLE001
        return None
