"""Hand gestures (Phase 10): hold an open palm up to the webcam for about a second to wake JARVIS.

Uses MediaPipe's Gesture Recognizer on the CPU at ~8 frames a second. Off by default (it uses the camera;
your camera light shows when it's on). Turn it on with voice.gestures: true, the tray menu, or by asking.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable

from jarvis.config import DATA_DIR

log = logging.getLogger(__name__)
MODEL = DATA_DIR / "models" / "gesture_recognizer.task"
MODEL_URL = ("https://storage.googleapis.com/mediapipe-models/gesture_recognizer/gesture_recognizer/float16/latest/"
             "gesture_recognizer.task")


class GestureWatcher:
    def __init__(self, on_wake: Callable[[], None], hold_seconds: float = 0.8, camera: int = 0) -> None:
        self.on_wake, self.hold, self.camera = on_wake, hold_seconds, camera
        self._stop = threading.Event()
        self.paused = False
        self.thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self.thread = threading.Thread(target=self._run, daemon=True, name="gestures")
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        os.environ.setdefault("GLOG_minloglevel", "2")
        import cv2
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision
        if not MODEL.exists():
            import urllib.request
            MODEL.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(MODEL_URL, MODEL)
        rec = vision.GestureRecognizer.create_from_options(vision.GestureRecognizerOptions(
            base_options=BaseOptions(model_asset_path=str(MODEL)), running_mode=vision.RunningMode.VIDEO, num_hands=1))
        from jarvis.camera import choose
        cap = cv2.VideoCapture(choose(), cv2.CAP_DSHOW)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 360)
        if not cap.isOpened():
            log.warning("gestures: no camera")
            return
        palm_since, cooldown, t0 = 0.0, 0.0, time.monotonic()
        try:
            while not self._stop.is_set():
                if self.paused:
                    time.sleep(0.3)
                    continue
                ok, frame = cap.read()
                if not ok:
                    time.sleep(0.2)
                    continue
                img = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                res = rec.recognize_for_video(img, int((time.monotonic() - t0) * 1000))
                top = res.gestures[0][0] if res.gestures and res.gestures[0] else None
                now = time.monotonic()
                if top and top.category_name == "Open_Palm" and top.score > 0.6 and now > cooldown:
                    palm_since = palm_since or now
                    if now - palm_since >= self.hold:
                        log.info("woke by open palm (%.2f)", top.score)
                        self.on_wake()
                        palm_since, cooldown = 0.0, now + 4
                else:
                    palm_since = 0.0
                time.sleep(0.12)
        finally:
            cap.release()
            rec.close()
