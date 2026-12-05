"""Stark mode: the webcam watches your hands, and the HUD turns them into Iron Man tech.

Modes (say them, or swipe two fingers ✌ left/right to go to the previous/next one):
  repulsor  - an open palm charges a repulsor in your hand; push your palm toward the camera to fire it
  draw      - pinch (thumb + index) to draw in the air; 👍 sends the drawing to the whiteboard, 👎 undoes,
              hold a fist to clear
  hologram  - a 3D hologram you handle: fist = grab and rotate, pinch = move, pinch with both hands = resize,
              open-palm swipe = spin, 👍 = export an STL for 3D printing, 👎 = reset the view
  mouse     - air mouse: your index finger moves the Windows cursor, pinch = click (hold to drag),
              fist + move up/down = scroll

This module does the camera and hand tracking (MediaPipe, on the CPU) and the air mouse; the HUD does all the
visuals. Frames + hand data go to the HUD ~20 times a second over the event bus."""

from __future__ import annotations

import base64
import logging
import math
import os
import threading
import time
from typing import Any

from jarvis.events import bus

log = logging.getLogger(__name__)
MODES = ("repulsor", "draw", "hologram", "molecule", "graph", "physics", "mouse")
GESTURE_WATCHER = None    # the palm-to-wake watcher; it shares the camera, so it pauses during Stark mode
FPS = 20


def _d(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


class Hand:
    """Per-hand state that needs memory across frames: pinch hysteresis and a debounced ('stable') gesture."""

    def __init__(self) -> None:
        self.pinched = False
        self.raw, self.count, self.stable = "", 0, "None"
        self.since = time.monotonic()

    def update(self, gesture: str, pinch: float) -> str | None:
        self.pinched = pinch < (0.5 if self.pinched else 0.33)
        if gesture == self.raw:
            self.count += 1
        else:
            self.raw, self.count = gesture, 1
        if self.count >= 3 and gesture != self.stable:
            self.stable, self.since = gesture, time.monotonic()
            return gesture
        return None


SWIPE_MODES = ("repulsor", "draw", "hologram", "molecule", "graph", "physics")   # air mouse: by voice/button only


class SwipeDetector:
    """Spots a deliberate swipe: two fingers up (✌) sweeping at least ~22% of the camera's width sideways in under
    half a second, mostly horizontally. Other gestures (open palms splitting a molecule, fists, pinches) never count."""
    MIN_DX, MAX_T, COOLDOWN = 0.22, 0.5, 0.9

    def __init__(self) -> None:
        self.track: dict[str, list[tuple[float, float, float]]] = {}
        self.cool_until = 0.0

    def update(self, side: str, t: float, x: float, y: float, open_now: bool, open_stable: bool) -> str | None:
        tr = self.track.setdefault(side, [])
        if not open_now:
            tr.clear()
            return None
        if not tr and not open_stable:   # a swipe has to start from a clear ✌
            return None
        tr.append((t, x, y))
        while tr and t - tr[0][0] > self.MAX_T:
            tr.pop(0)
        if t < self.cool_until or len(tr) < 3:
            return None
        dx, dy = tr[-1][1] - tr[0][1], tr[-1][2] - tr[0][2]
        if abs(dx) >= self.MIN_DX and abs(dy) <= 0.6 * abs(dx):
            tr.clear()
            self.cool_until = t + self.COOLDOWN
            return "right" if dx > 0 else "left"
        return None


class AirMouse:
    BOX = (0.2, 0.15, 0.8, 0.75)   # the part of the camera view that maps to the whole screen

    def __init__(self) -> None:
        import ctypes
        self.u = ctypes.windll.user32
        self.w, self.h = self.u.GetSystemMetrics(0), self.u.GetSystemMetrics(1)
        self.x = self.y = None
        self.down = False
        self.scroll_y = None

    def update(self, tip: tuple[float, float], pinched: bool, fist: bool, palm_y: float) -> None:
        bx0, by0, bx1, by1 = self.BOX
        tx = min(max((tip[0] - bx0) / (bx1 - bx0), 0), 1) * (self.w - 1)
        ty = min(max((tip[1] - by0) / (by1 - by0), 0), 1) * (self.h - 1)
        if self.x is None:
            self.x, self.y = tx, ty
        dist = math.hypot(tx - self.x, ty - self.y)
        a = 0.18 if dist < 25 else 0.45 if dist < 120 else 0.7     # steady when still, quick when moving
        self.x += (tx - self.x) * a
        self.y += (ty - self.y) * a
        if fist:   # fist + move up/down = scroll, cursor stays put
            if self.scroll_y is not None:
                dy = palm_y - self.scroll_y
                if abs(dy) > 0.012:
                    self.u.mouse_event(0x0800, 0, 0, int(-dy * 2400), 0)   # MOUSEEVENTF_WHEEL
                    self.scroll_y = palm_y
            else:
                self.scroll_y = palm_y
            return
        self.scroll_y = None
        self.u.SetCursorPos(int(self.x), int(self.y))
        if pinched and not self.down:
            self.u.mouse_event(0x0002, 0, 0, 0, 0); self.down = True     # left down
        elif not pinched and self.down:
            self.u.mouse_event(0x0004, 0, 0, 0, 0); self.down = False    # left up

    def release(self) -> None:
        if self.down:
            self.u.mouse_event(0x0004, 0, 0, 0, 0)
            self.down = False


class StarkMode:
    def __init__(self, camera: int = 0) -> None:
        self.camera = camera
        self.mode = "repulsor"
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.error = ""
        self._resume_watcher = False

    @property
    def on(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, mode: str = "repulsor") -> str:
        if mode in MODES:
            self.mode = mode
        if self.on:
            self._state()
            return "already on"
        w = GESTURE_WATCHER
        self._resume_watcher = bool(w and w.running)
        if self._resume_watcher:
            w.stop()
            time.sleep(0.6)   # let it release the camera
        self._stop.clear()
        self.error = ""
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="stark")
        self.thread.start()
        self._ready.wait(8)
        if self.error:
            return self.error
        self._state()
        return "on"

    def stop(self) -> None:
        self._stop.set()
        if self.thread:
            self.thread.join(timeout=3)
        bus.emit("stark_state", on=False, mode=self.mode)
        if self._resume_watcher and GESTURE_WATCHER:
            GESTURE_WATCHER.start()

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self._state()

    def _state(self) -> None:
        bus.emit("stark_state", on=True, mode=self.mode)

    # ---------------------------------------------------------------------------------------------- loop
    def _run(self) -> None:
        os.environ.setdefault("GLOG_minloglevel", "2")
        try:
            import cv2
            import mediapipe as mp
            from mediapipe.tasks.python import BaseOptions, vision
            from jarvis.voice.gestures import MODEL
            from jarvis.camera import choose

            def make_rec():
                return vision.GestureRecognizer.create_from_options(vision.GestureRecognizerOptions(
                    base_options=BaseOptions(model_asset_path=str(MODEL)), running_mode=vision.RunningMode.VIDEO,
                    num_hands=2, min_hand_detection_confidence=0.6, min_hand_presence_confidence=0.5,
                    min_tracking_confidence=0.5))
            rec = make_rec()
            self.camera = choose()
            cap = cv2.VideoCapture(self.camera, cv2.CAP_DSHOW)
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))   # lets the camera run at full speed
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 360)
            cap.set(cv2.CAP_PROP_FPS, 60)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)     # no queue of stale frames = no lag behind your hand
            if not cap.isOpened() or not cap.read()[0]:
                self.error = "I can't open the camera. Is another app using it, or is it blocked in privacy settings?"
                self._ready.set()
                return
        except Exception as e:
            log.exception("stark start")
            self.error = f"Stark mode couldn't start: {e}"
            self._ready.set()
            return
        self._ready.set()
        log.info("stark mode on (%s)", self.mode)
        hands: dict[str, Hand] = {}
        mouse: AirMouse | None = None
        t0, last_emit, frames, fps_t, fps = time.monotonic(), 0.0, 0, time.monotonic(), 0.0
        swipe = SwipeDetector()
        # A grabber thread keeps only the newest camera frame; tracking always works on "now", never a backlog.
        latest: dict = {"frame": None, "n": 0}
        fresh = threading.Event()

        def grab() -> None:
            while not self._stop.is_set():
                ok, f = cap.read()
                if ok:
                    latest["frame"], latest["n"] = f, latest["n"] + 1
                    fresh.set()
                else:
                    time.sleep(0.02)
        threading.Thread(target=grab, daemon=True, name="stark-cam").start()
        seen_n, last_ts, errors = 0, -1, 0
        try:
            while not self._stop.is_set():
                if not fresh.wait(0.5):
                    continue
                fresh.clear()
                frame, n = latest["frame"], latest["n"]
                if frame is None or n == seen_n:
                    continue
                seen_n = n
                if frame.shape[1] != 640:
                    frame = cv2.resize(frame, (640, 360))
                frame = cv2.flip(frame, 1)    # mirror: move your right hand right, it moves right on screen
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                ts = max(last_ts + 1, int((time.monotonic() - t0) * 1000))   # must strictly increase
                last_ts = ts
                try:
                    res = rec.recognize_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), ts)
                    errors = 0
                except Exception:
                    errors += 1   # one bad frame must never kill tracking
                    log.warning("stark: frame skipped (%d)", errors, exc_info=errors == 1)
                    if errors >= 5:   # keeps failing: rebuild the recogniser and carry on
                        try:
                            rec.close()
                        except Exception:
                            pass
                        rec, t0, last_ts, errors = make_rec(), time.monotonic(), 0, 0
                    continue
                now = time.monotonic()
                out, events, seen = [], [], set()
                for i, lms in enumerate(res.hand_landmarks or []):
                    side = res.handedness[i][0].category_name if res.handedness and res.handedness[i] else f"H{i}"
                    if side in seen:   # (MediaPipe's labels assume a mirrored selfie image, which this is)
                        side += "2"
                    seen.add(side)
                    g = res.gestures[i][0] if res.gestures and res.gestures[i] else None
                    gname = g.category_name if g and g.score > 0.55 else "None"
                    pts = [(p.x, p.y, p.z) for p in lms]
                    palm_size = max(_d(pts[0], pts[9]), 1e-3)
                    pinch = _d(pts[4], pts[8]) / palm_size
                    st = hands.setdefault(side, Hand())
                    changed = st.update(gname, pinch)
                    if changed:
                        events.append({"hand": side, "gesture": changed})
                    cx = sum(pts[k][0] for k in (0, 5, 9, 13, 17)) / 5
                    cy = sum(pts[k][1] for k in (0, 5, 9, 13, 17)) / 5
                    out.append({"side": side, "lm": [[round(x, 4), round(y, 4), round(z, 4)] for x, y, z in pts],
                                "gesture": st.stable, "score": round(g.score, 2) if g else 0,
                                "pinch": st.pinched, "pinch_d": round(pinch, 3),
                                "palm": [round(cx, 4), round(cy, 4)], "size": round(palm_size, 4)})
                for gone in set(hands) - seen:
                    del hands[gone]

                # Two fingers up (✌) swiped left or right switches mode (right = next, left = previous)
                for h in out:
                    sw = swipe.update(h["side"], now, h["lm"][8][0], h["lm"][8][1],
                                      hands[h["side"]].raw in ("Victory", "None") and not h["pinch"],
                                      hands[h["side"]].raw == "Victory" or h["gesture"] == "Victory")
                    if sw:
                        cyc = SWIPE_MODES
                        i = cyc.index(self.mode) if self.mode in cyc else -1
                        self.mode = cyc[(i + (1 if sw == "right" else -1)) % len(cyc)]
                        events.append({"hand": h["side"], "gesture": f"swipe_{sw}"})
                        self._state()
                        break

                if self.mode == "mouse" and out:
                    mouse = mouse or AirMouse()
                    h = next((x for x in out if x["side"].startswith("Right")), out[0])
                    mouse.update(tuple(h["lm"][8][:2]), h["pinch"], h["gesture"] == "Closed_Fist", h["palm"][1])
                elif mouse:
                    mouse.release()

                frames += 1
                if now - fps_t >= 1:
                    fps, frames, fps_t = frames / (now - fps_t), 0, now
                if now - last_emit >= 1 / 45 or events:   # every tracked frame (the camera gives ~30/s)
                    last_emit = now
                    ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 62])
                    bus.emit("stark", mode=self.mode, hands=out, events=events, fps=round(fps, 1),
                             frame=base64.b64encode(jpg.tobytes()).decode() if ok else "")
        except Exception:
            log.exception("stark loop")
        finally:
            if mouse:
                mouse.release()
            cap.release()
            rec.close()
            log.info("stark mode off")


ENGINE = StarkMode()


def save_stl(name: str, stl: str) -> str:
    """The HUD exports the hologram as ASCII STL; save it for 3D printing."""
    import re
    from datetime import datetime
    from pathlib import Path
    folder = Path.home() / "Documents" / "JARVIS" / "3D"
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w-]+", "-", name or "hologram").strip("-") or "hologram"
    out = folder / f"{safe}-{datetime.now():%Y%m%d-%H%M%S}.stl"
    out.write_text(stl, encoding="ascii", errors="ignore")
    bus.emit("notice", text=f"Saved {out.name} for 3D printing")
    log.info("saved STL %s (%d KB)", out, out.stat().st_size // 1024)
    return str(out)
