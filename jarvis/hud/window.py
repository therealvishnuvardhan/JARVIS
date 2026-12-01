"""The HUD window: Microsoft Edge in app mode (no tabs or address bar), fullscreen.

Edge ships with Windows 11, so there's nothing extra to install. A separate browser profile in
data/hud-browser keeps it apart from your normal browsing. pywin32 shows and hides the window.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
import webbrowser
from pathlib import Path

from jarvis.config import DATA_DIR

log = logging.getLogger(__name__)
TITLE = "J.A.R.V.I.S. HUD"
EDGE_PATHS = [
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
]


def _edge() -> str | None:
    for p in EDGE_PATHS:
        if p.exists():
            return str(p)
    return shutil.which("msedge")


def _find_window(include_hidden: bool = False) -> int | None:
    import win32gui
    found: list[int] = []

    def check(hwnd, _):
        if TITLE in win32gui.GetWindowText(hwnd) and (include_hidden or win32gui.IsWindowVisible(hwnd)):
            # Edge has helper windows with the same title and no size; skip those.
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if r - l > 200 and b - t > 200:
                found.append(hwnd)
    win32gui.EnumWindows(check, None)
    return found[0] if found else None


MEETING_TITLE = re.compile(r"zoom meeting|zoom webinar|microsoft teams.*(meeting|call)|(meeting|call).*microsoft teams|"
                           r"^meet [-–]|google meet|webex|discord.*(voice|call|stage)|skype.*call", re.I)


def user_busy() -> str | None:
    """'meeting' or 'fullscreen' when the user is in a call, a game or a fullscreen video; else None.
    JARVIS then answers by voice only and keeps the HUD out of the way."""
    import win32api
    import win32gui
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd or hwnd == _find_window(include_hidden=True):
            return None
        title = win32gui.GetWindowText(hwnd)
        if win32gui.GetClassName(hwnd) in ("Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow"):
            return None
        if MEETING_TITLE.search(title):
            return "meeting"
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        mon = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd))["Monitor"]
        if l <= mon[0] and t <= mon[1] and r >= mon[2] and b >= mon[3]:
            return "fullscreen"
    except Exception:
        return None
    return None


class HudWindow:
    def __init__(self, url: str, fullscreen: bool = True) -> None:
        self.url, self.fullscreen = url, fullscreen
        self._lock = threading.Lock()

    @staticmethod
    def close_stale() -> int:
        """Close HUD browser windows left over from an earlier run (they'd keep showing the old page)."""
        import psutil
        profile = str(DATA_DIR / "hud-browser").lower()
        killed = 0
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                if (p.info["name"] or "").lower() == "msedge.exe" and profile in " ".join(p.info["cmdline"] or []).lower():
                    p.kill()
                    killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if killed:
            time.sleep(1.0)
        return killed

    def open(self) -> None:
        """Start the HUD window (if it isn't already open)."""
        if _find_window(include_hidden=True):
            return
        edge = _edge()
        if not edge:
            log.warning("Edge not found; opening the HUD in the default browser")
            webbrowser.open(self.url)
            return
        args = [edge, f"--app={self.url}", f"--user-data-dir={DATA_DIR / 'hud-browser'}", "--no-first-run",
                "--no-default-browser-check", "--disable-features=Translate,msEdgeSidebarV2,CalculateNativeWinOcclusion",
                "--autoplay-policy=no-user-gesture-required",
                # Keep the HUD rendering while it's hidden, so it appears instantly instead of flashing grey
                # while Edge wakes a suspended page back up.
                "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling"]
        if self.fullscreen:
            args.append("--start-fullscreen")
        subprocess.Popen(args, creationflags=subprocess.DETACHED_PROCESS)

    def show(self) -> None:
        """Bring the HUD to the front (opening it if it was closed)."""
        threading.Thread(target=self._show, daemon=True).start()

    def _show(self) -> None:
        import win32api
        import win32con
        import win32gui
        with self._lock:
            hwnd = _find_window(include_hidden=True)
            if not hwnd:
                self.open()
                for _ in range(40):
                    time.sleep(0.1)
                    if hwnd := _find_window():
                        break
                if not hwnd:
                    return
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                # Windows only lets the foreground app take focus; a tap of Alt lifts that restriction.
                win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
                win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
                win32gui.SetForegroundWindow(hwnd)
            except Exception as e:
                log.debug("couldn't focus HUD: %s", e)

    def close(self) -> None:
        import win32con
        import win32gui
        hwnd = _find_window(include_hidden=True)
        if hwnd:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass

    def hide(self) -> None:
        """Hide the HUD completely (not even in the taskbar). It keeps running, so it reappears instantly."""
        import win32con
        import win32gui
        hwnd = _find_window(include_hidden=True)
        if hwnd:
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
            except Exception as e:
                log.debug("couldn't hide HUD: %s", e)

    def open_hidden(self) -> None:
        """Start the HUD window and hide it as soon as it appears (for running in the background)."""
        self.open()

        def hide_when_ready() -> None:
            for _ in range(100):
                time.sleep(0.1)
                if _find_window():
                    self.hide()
                    return
        threading.Thread(target=hide_when_ready, daemon=True).start()
