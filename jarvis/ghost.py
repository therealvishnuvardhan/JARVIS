"""Ghost Protocol: a security lockdown. The HUD turns red with a danger alert and a siren, and JARVIS:
  - hides the desktop (minimises every window) behind the red HUD
  - wipes the clipboard
  - captures evidence: a webcam photo and a screenshot (saved privately in data/ghost/)
  - alerts the owner on WhatsApp
  - arms a sentry: the webcam watches for movement; an intruder triggers the alarm, a photo and an alert
  - optionally locks the PC after a countdown, and closes chosen apps
  - only listens to the owner's voice until it's disengaged
Settings live in config.yaml under ghost: (JARVIS can change them)."""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from jarvis.camera import choose as choose_camera
from jarvis.config import DATA_DIR
from jarvis.events import bus

log = logging.getLogger(__name__)
GHOST_DIR = DATA_DIR / "ghost"
DEFAULTS = {"hide_windows": True, "clear_clipboard": True, "capture": True, "sentry": True, "alert_phone": True,
            "lock_after_seconds": 0, "close_apps": [], "siren": True, "sentry_sensitivity": 1.0}
CFG = None   # set by main


def settings() -> dict[str, Any]:
    """Defaults, overridden by the ghost: section of config.yaml (read fresh, so changes apply at once)."""
    s = dict(DEFAULTS)
    try:
        import yaml
        from jarvis.config import ROOT
        g = (yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}).get("ghost") or {}
        s.update({k: v for k, v in g.items() if k in DEFAULTS})
    except Exception:
        pass
    return s


def _camera_photo(path: Path) -> bytes | None:
    import cv2
    cap = cv2.VideoCapture(choose_camera(), cv2.CAP_DSHOW)
    try:
        if not cap.isOpened():
            return None
        for _ in range(6):   # let auto-exposure settle
            cap.read()
        ok, frame = cap.read()
        if not ok:
            return None
        cv2.imwrite(str(path), frame)
        small = cv2.resize(frame, (320, 180))
        return cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes()
    finally:
        cap.release()


def _screenshot(path: Path) -> None:
    import mss
    import mss.tools
    with mss.mss() as s:
        shot = s.grab(s.monitors[1])
        mss.tools.to_png(shot.rgb, shot.size, output=str(path))


class GhostProtocol:
    def __init__(self) -> None:
        self.active = False
        self.since: datetime | None = None
        self.folder: Path | None = None
        self.events: list[str] = []
        self.intrusions = 0
        self._stop = threading.Event()
        self._sentry: threading.Thread | None = None

    # ------------------------------------------------------------------------------------------ engage
    def engage(self, reason: str = "voice") -> str:
        if self.active:
            return "Ghost Protocol is already active."
        s = settings()
        self.active, self.since, self.intrusions, self.events = True, datetime.now(), 0, []
        self.folder = GHOST_DIR / self.since.strftime("%Y%m%d-%H%M%S")
        self.folder.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        steps = [k for k, on in (("hide_windows", s["hide_windows"]), ("clear_clipboard", s["clear_clipboard"]),
                                 ("capture", s["capture"]), ("alert_phone", s["alert_phone"]),
                                 ("close_apps", bool(s["close_apps"])), ("sentry", s["sentry"]),
                                 ("lock", s["lock_after_seconds"] > 0)) if on]
        bus.emit("ghost", active=True, reason=reason, steps=steps, siren=bool(s["siren"]),
                 lock_after=int(s["lock_after_seconds"]))
        self._log(f"engaged ({reason})")
        threading.Thread(target=self._run_steps, args=(s,), daemon=True, name="ghost").start()
        return "Ghost Protocol engaged."

    def _step(self, key: str, ok: bool, detail: str = "") -> None:
        bus.emit("ghost_step", step=key, ok=ok, detail=detail)
        self._log(f"{key}: {'ok' if ok else 'failed'} {detail}")

    def _run_steps(self, s: dict) -> None:
        time.sleep(1.2)   # let the alarm start first
        if s["hide_windows"]:
            try:
                import ctypes
                u = ctypes.windll.user32
                for k, up in ((0x5B, 0), (0x4D, 0), (0x4D, 2), (0x5B, 2)):   # Win+M: minimise all
                    u.keybd_event(k, 0, up, 0)
                time.sleep(0.4)
                bus.emit("hud_window", action="show")   # the red HUD stays in front
                self._step("hide_windows", True)
            except Exception as e:
                self._step("hide_windows", False, str(e))
        if s["clear_clipboard"]:
            try:
                import win32clipboard as cb
                cb.OpenClipboard(); cb.EmptyClipboard(); cb.CloseClipboard()
                self._step("clear_clipboard", True)
            except Exception as e:
                self._step("clear_clipboard", False, str(e))
        thumb = None
        if s["capture"]:
            try:
                from jarvis import stark
                if stark.ENGINE.on:      # the camera is needed: Stark mode steps aside
                    stark.ENGINE.stop()
                thumb = _camera_photo(self.folder / "camera.jpg")
                _screenshot(self.folder / "screen.png")
                self._step("capture", True, "photo + screenshot saved" if thumb else "screenshot saved (no camera)")
            except Exception as e:
                self._step("capture", False, str(e))
        if s["alert_phone"]:
            bus.emit("alert", title="Ghost Protocol engaged",
                     text=f"Lockdown started at {self.since:%I:%M %p}. Evidence is being saved; sentry "
                          f"{'armed' if s['sentry'] else 'off'}.")
            self._step("alert_phone", True)
        if s["close_apps"]:
            from jarvis.tools.apps import close_app
            closed = []
            for app in s["close_apps"]:
                try:
                    close_app(app); closed.append(app)
                except Exception:
                    pass
            self._step("close_apps", True, ", ".join(closed))
        if s["sentry"]:
            self._sentry = threading.Thread(target=self._sentry_loop, args=(float(s["sentry_sensitivity"]),),
                                            daemon=True, name="ghost-sentry")
            self._sentry.start()
            self._step("sentry", True, "camera watching for movement")
        if thumb:
            bus.emit("ghost_capture", image=base64.b64encode(thumb).decode())
        if s["lock_after_seconds"] > 0:
            if not self._stop.wait(float(s["lock_after_seconds"])) and self.active:
                import ctypes
                ctypes.windll.user32.LockWorkStation()
                self._step("lock", True, "PC locked")

    # ------------------------------------------------------------------------------------------ sentry
    def _sentry_loop(self, sensitivity: float) -> None:
        import cv2
        import numpy as np
        time.sleep(2.5)
        cap = cv2.VideoCapture(choose_camera(), cv2.CAP_DSHOW)
        if not cap.isOpened():
            self._log("sentry: no camera")
            return
        prev, hits, armed_at, last_alarm = None, 0, time.monotonic() + 4, 0.0
        thresh = 0.035 / max(sensitivity, 0.1)   # fraction of the picture that must change
        try:
            while not self._stop.is_set():
                ok, frame = cap.read()
                if not ok:
                    time.sleep(0.3)
                    continue
                g = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(frame, (320, 180)), cv2.COLOR_BGR2GRAY), (9, 9), 0)
                if prev is not None:
                    changed = float(np.mean(cv2.absdiff(g, prev) > 28))
                    hits = hits + 1 if changed > thresh else 0
                    now = time.monotonic()
                    if hits >= 3 and now > armed_at and now - last_alarm > 30:
                        last_alarm = now
                        self._intruder(frame, changed)
                prev = g
                time.sleep(0.25)
        finally:
            cap.release()

    def _intruder(self, frame, changed: float) -> None:
        import cv2
        self.intrusions += 1
        path = self.folder / f"intruder-{self.intrusions}-{datetime.now():%H%M%S}.jpg"
        cv2.imwrite(str(path), frame)
        thumb = cv2.imencode(".jpg", cv2.resize(frame, (320, 180)), [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes()
        self._log(f"INTRUDER: movement {changed:.0%} -> {path.name}")
        bus.emit("ghost_intruder", count=self.intrusions, image=base64.b64encode(thumb).decode(),
                 time=datetime.now().strftime("%I:%M:%S %p"))
        bus.emit("alert", title="Ghost Protocol: movement detected",
                 text=f"Someone moved in front of your laptop at {datetime.now():%I:%M %p}. Photo saved.")

    # ------------------------------------------------------------------------------------------ disengage
    def disengage(self) -> str:
        if not self.active:
            return "Ghost Protocol isn't active."
        self._stop.set()
        self.active = False
        mins = (datetime.now() - self.since).total_seconds() / 60 if self.since else 0
        self._log("disengaged")
        bus.emit("ghost", active=False)
        where = f" Evidence is in {self.folder}." if self.folder else ""
        return (f"Ghost Protocol disengaged after {mins:.0f} minutes. Intrusions detected: {self.intrusions}.{where}")

    def status(self) -> str:
        if not self.active:
            return "Ghost Protocol is off."
        return (f"Ghost Protocol active since {self.since:%I:%M %p}; sentry "
                f"{'running' if self._sentry and self._sentry.is_alive() else 'off'}; intrusions: {self.intrusions}.")

    def _log(self, text: str) -> None:
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}"
        self.events.append(line)
        log.info("ghost: %s", text)
        try:
            GHOST_DIR.mkdir(parents=True, exist_ok=True)
            with open(GHOST_DIR / "log.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


PROTOCOL = GhostProtocol()
