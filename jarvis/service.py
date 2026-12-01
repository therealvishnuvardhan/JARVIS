"""Running JARVIS in the background, always on: one instance only, a tray icon, and start at Windows login.

    python -m jarvis --install     start JARVIS with Windows (no console window) and start it now
    python -m jarvis --uninstall   stop starting with Windows
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Callable

from jarvis.config import DATA_DIR, ROOT

log = logging.getLogger(__name__)
MUTEX_NAME = "Local\\JARVIS-assistant-single-instance"
STARTUP_DIR = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"
SHORTCUT = STARTUP_DIR / "JARVIS.lnk"
_mutex = None


# ---------------------------------------------------------------- one JARVIS at a time

def claim_single_instance() -> bool:
    """True if this is the only JARVIS running. Keeps the mutex for the life of the process."""
    global _mutex
    import win32api
    import win32event
    import winerror
    _mutex = win32event.CreateMutex(None, False, MUTEX_NAME)
    return win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS


def wake_running_instance(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/wake", timeout=3).read()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- background output

def redirect_output() -> Path:
    """pythonw has no console: send anything printed to a log file instead of crashing."""
    path = DATA_DIR / "logs" / "console.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 2_000_000:
        path.replace(path.with_suffix(".old.log"))
    f = open(path, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = f
    return path


# ---------------------------------------------------------------- start with Windows

def _pythonw() -> Path:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return w if w.exists() else exe


def install() -> str:
    """Create a Startup-folder shortcut that runs JARVIS in the background at login, and start it now."""
    import win32com.client
    STARTUP_DIR.mkdir(parents=True, exist_ok=True)
    shell = win32com.client.Dispatch("WScript.Shell")
    lnk = shell.CreateShortcut(str(SHORTCUT))
    lnk.TargetPath = str(_pythonw())
    lnk.Arguments = "-m jarvis --background"
    lnk.WorkingDirectory = str(ROOT)
    lnk.Description = "J.A.R.V.I.S. personal assistant"
    lnk.Save()
    start_background()
    return str(SHORTCUT)


def uninstall() -> bool:
    if SHORTCUT.exists():
        SHORTCUT.unlink()
        return True
    return False


def restart_later(delay: float = 5.0) -> None:
    """Start a fresh background JARVIS after `delay` seconds (the current one quits in the meantime)."""
    code = (f"import time, subprocess; time.sleep({delay}); "
            f"subprocess.Popen([r'{_pythonw()}', '-m', 'jarvis', '--background'], cwd=r'{ROOT}', "
            f"creationflags=0x00000008 | 0x00000200, close_fds=True)")
    subprocess.Popen([str(_pythonw()), "-c", code], cwd=str(ROOT),
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)


def start_background() -> None:
    subprocess.Popen([str(_pythonw()), "-m", "jarvis", "--background"], cwd=str(ROOT),
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)


# ---------------------------------------------------------------- tray icon

def _icon_image(paused: bool = False):
    from PIL import Image, ImageDraw, ImageFilter
    s = 64
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    col = (120, 120, 130, 255) if paused else (69, 214, 255, 255)
    d.ellipse((3, 3, s - 4, s - 4), outline=col, width=4)
    d.polygon([(s / 2, s - 14), (14, 18), (s - 14, 18)], outline=col, width=4)  # the reactor triangle
    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((s / 2 - 7, 26, s / 2 + 7, 40), fill=(230, 250, 255, 255))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(2)))
    return img


class Tray:
    """The icon by the clock. Wake, pause the mic, open the log, quit."""

    def __init__(self, on_wake: Callable[[], None], on_quit: Callable[[], None],
                 on_pause: Callable[[bool], None] | None = None,
                 toggles: list[tuple[str, Callable[[], bool], Callable[[bool], None]]] | None = None) -> None:
        """toggles: extra on/off menu items as (label, is_on, set_on)."""
        self.on_wake, self.on_quit, self.on_pause = on_wake, on_quit, on_pause
        self.toggles = toggles or []
        self.paused = False
        self.icon = None

    def start(self) -> None:
        import pystray
        from pystray import Menu, MenuItem as Item

        def toggle_pause(icon, item):
            self.paused = not self.paused
            if self.on_pause:
                self.on_pause(self.paused)
            icon.icon = _icon_image(self.paused)
            icon.title = "J.A.R.V.I.S. (listening paused)" if self.paused else "J.A.R.V.I.S."

        extra = [Item(label, (lambda s, g: lambda icon, item: s(not g()))(set_on, is_on),
                      checked=(lambda g: lambda item: g())(is_on)) for label, is_on, set_on in self.toggles]
        menu = Menu(
            Item("Wake JARVIS", lambda icon, item: self.on_wake(), default=True),
            Item("Pause listening", toggle_pause, checked=lambda item: self.paused),
            *extra,
            Menu.SEPARATOR,
            Item("Open log", lambda icon, item: os.startfile(DATA_DIR / "logs" / "jarvis.log")),
            Item("Settings (config.yaml)", lambda icon, item: os.startfile(ROOT / "config.yaml")),
            Menu.SEPARATOR,
            Item("Quit JARVIS", lambda icon, item: (icon.stop(), self.on_quit())),
        )
        self.icon = pystray.Icon("jarvis", _icon_image(), "J.A.R.V.I.S.", menu)
        threading.Thread(target=self.icon.run, daemon=True, name="tray").start()

    def notify(self, title: str, text: str) -> None:
        try:
            if self.icon:
                self.icon.notify(text, title)
        except Exception:
            pass

    def stop(self) -> None:
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
