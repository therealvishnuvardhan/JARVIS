"""The HUD window: Microsoft Edge in app mode (no tabs or address bar), fullscreen.

Edge ships with Windows 11, so there's nothing extra to install. A separate browser profile in
data/hud-browser keeps it apart from your normal browsing. pywin32 shows and hides the window.
"""

from __future__ import annotations

import logging
import os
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


def _find_window() -> int | None:
    import win32gui
    found: list[int] = []

    def check(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and TITLE in win32gui.GetWindowText(hwnd):
            found.append(hwnd)
    win32gui.EnumWindows(check, None)
    return found[0] if found else None


class HudWindow:
    def __init__(self, url: str, fullscreen: bool = True) -> None:
        self.url, self.fullscreen = url, fullscreen
        self._lock = threading.Lock()

    def open(self) -> None:
        """Start the HUD window (if it isn't already open)."""
        if _find_window():
            return
        edge = _edge()
        if not edge:
            log.warning("Edge not found; opening the HUD in the default browser")
            webbrowser.open(self.url)
            return
        args = [edge, f"--app={self.url}", f"--user-data-dir={DATA_DIR / 'hud-browser'}", "--no-first-run",
                "--no-default-browser-check", "--disable-features=Translate,msEdgeSidebarV2",
                "--autoplay-policy=no-user-gesture-required"]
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
            hwnd = _find_window()
            if not hwnd:
                self.open()
                for _ in range(40):
                    time.sleep(0.1)
                    if hwnd := _find_window():
                        break
                if not hwnd:
                    return
            try:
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
        hwnd = _find_window()
        if hwnd:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass

    def hide(self) -> None:
        """Minimize the HUD (it keeps running, so it reappears instantly)."""
        import win32con
        import win32gui
        hwnd = _find_window()
        if hwnd:
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            except Exception as e:
                log.debug("couldn't minimize HUD: %s", e)
