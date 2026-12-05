"""Which webcam to use. Plug in an external webcam and JARVIS prefers it (external cameras get the higher
DirectShow numbers on Windows); or pin one with the 'camera' setting (config hud.camera: auto | 0 | 1 | ...)."""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)
CFG = None   # set by main
_cache: tuple[float, list[dict]] = (0.0, [])
_lock = threading.Lock()


def probe(max_index: int = 5, force: bool = False) -> list[dict]:
    """Cameras that actually open and deliver a frame: [{'index': 0, 'width': 640, 'height': 480}, ...]."""
    global _cache
    with _lock:
        if not force and time.monotonic() - _cache[0] < 20:
            return _cache[1]
        import cv2
        found = []
        for i in range(max_index):
            cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
            try:
                if cap.isOpened() and cap.read()[0]:
                    found.append({"index": i, "width": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                                  "height": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))})
            finally:
                cap.release()
        _cache = (time.monotonic(), found)
        return found


def choose() -> int:
    """The camera to open now: the configured one if set (and present), else the newest/external one."""
    want = "auto"
    if CFG is not None:
        want = str(CFG.hud.get("camera", "auto")).strip().lower()
    if want not in ("", "auto"):
        try:
            return int(want)
        except ValueError:
            pass
    cams = probe()
    if not cams:
        return 0
    pick = cams[-1]["index"]   # with a USB webcam plugged in, that's the external one
    log.info("camera: using #%d of %s", pick, [c["index"] for c in cams])
    return pick
