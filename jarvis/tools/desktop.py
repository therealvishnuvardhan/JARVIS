"""Desktop control: windows (minimise, maximise, focus, snap), clipboard, typing and shortcuts, screenshots,
Windows Settings pages, running programs."""

from __future__ import annotations

import ctypes
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Literal

from jarvis.tools.registry import Tier, tool

user32 = ctypes.windll.user32


def _windows() -> list[tuple[int, str]]:
    import win32gui
    out: list[tuple[int, str]] = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and (t := win32gui.GetWindowText(h)).strip() and t not in ("Program Manager",):
            out.append((h, t))
    win32gui.EnumWindows(cb, None)
    return out


def find_window(name: str) -> tuple[int, str] | None:
    """Best window whose title contains the name (also matches the app's exe name)."""
    import psutil
    import win32process
    q = name.lower().strip()
    best = None
    for h, title in _windows():
        if "jarvis hud" in title.lower():
            continue
        hit = q in title.lower()
        if not hit:
            try:
                _, pid = win32process.GetWindowThreadProcessId(h)
                hit = q.replace(" ", "") in psutil.Process(pid).name().lower()
            except Exception:
                pass
        if hit:
            return h, title
    return best


def _focus(h: int) -> None:
    import win32con
    import win32gui
    if win32gui.IsIconic(h):
        win32gui.ShowWindow(h, win32con.SW_RESTORE)
    # Windows only lets the foreground app hand focus over; a tap of Alt makes it allow us.
    user32.keybd_event(0x12, 0, 0, 0); user32.keybd_event(0x12, 0, 2, 0)
    try:
        win32gui.SetForegroundWindow(h)
    except Exception:
        pass


def _tap(*vks: int) -> None:
    for k in vks:
        user32.keybd_event(k, 0, 0, 0)
    time.sleep(0.03)
    for k in reversed(vks):
        user32.keybd_event(k, 0, 2, 0)


@tool()
def window_control(app: str, action: Literal["focus", "minimize", "maximize", "restore", "snap_left", "snap_right"]
                   ) -> str:
    """Arrange an open window: bring it to the front, minimise, maximise, restore, or snap it to the left/right
    half of the screen (e.g. "put Chrome on the left and VS Code on the right").

    Args:
        app: Part of the window title or app name, e.g. "chrome", "antigravity", "whatsapp".
        action: focus, minimize, maximize, restore, snap_left or snap_right.
    """
    import win32con
    import win32gui
    w = find_window(app)
    if not w:
        return f"No open window matches '{app}'."
    h, title = w
    if action == "minimize":
        win32gui.ShowWindow(h, win32con.SW_MINIMIZE)
    elif action == "maximize":
        _focus(h); win32gui.ShowWindow(h, win32con.SW_MAXIMIZE)
    elif action == "restore":
        win32gui.ShowWindow(h, win32con.SW_RESTORE); _focus(h)
    elif action == "focus":
        _focus(h)
    else:
        _focus(h); time.sleep(0.15)
        _tap(0x5B, 0x25 if action == "snap_left" else 0x27)   # Win + Left/Right
        time.sleep(0.25); _tap(0x1B)                           # Esc: dismiss the Snap Assist picker
    return f"{action.replace('_', ' ').capitalize()}: {title}."


@tool()
def show_desktop() -> str:
    """Minimise everything and show the desktop (press again to bring the windows back)."""
    _tap(0x5B, 0x44)   # Win + D
    return "Showing the desktop."


# ------------------------------------------------------------------------------------------- clipboard

@tool()
def get_clipboard() -> str:
    """Read the text the user copied (to summarise, translate, fix or explain it)."""
    import win32clipboard as cb
    cb.OpenClipboard()
    try:
        if cb.IsClipboardFormatAvailable(cb.CF_UNICODETEXT):
            text = cb.GetClipboardData(cb.CF_UNICODETEXT)
            return f"[Clipboard]\n{text[:12000]}" if text.strip() else "The clipboard is empty."
        return "The clipboard has no text (maybe an image or files)."
    finally:
        cb.CloseClipboard()


@tool()
def set_clipboard(text: str) -> str:
    """Put text on the clipboard so the user can paste it (a reply you drafted, code, an address...).

    Args:
        text: What to copy.
    """
    import win32clipboard as cb
    cb.OpenClipboard()
    try:
        cb.EmptyClipboard()
        cb.SetClipboardText(text, cb.CF_UNICODETEXT)
    finally:
        cb.CloseClipboard()
    return "Copied to the clipboard; paste it with Ctrl+V."


# ------------------------------------------------------------------------------------------- keyboard

VK = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B, "enter": 0x0D,
      "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20, "backspace": 0x08,
      "delete": 0x2E, "del": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "up": 0x26,
      "down": 0x28, "left": 0x25, "right": 0x27, "printscreen": 0x2C, "insert": 0x2D,
      **{f"f{i}": 0x6F + i for i in range(1, 13)}}


def _vk(key: str) -> int:
    k = key.lower().strip()
    if k in VK:
        return VK[k]
    if len(k) == 1:
        return user32.VkKeyScanW(ord(k)) & 0xFF
    raise ValueError(f"unknown key '{key}'")


def _keys_scope(args):
    return ("keyboard", "Type and press keys in your open windows")


@tool(tier=Tier.CONFIRM, confirm="Press {keys} in the active window", scope=_keys_scope)
def press_keys(keys: str, app: str = "") -> str:
    """Press a keyboard shortcut, e.g. "ctrl+s", "alt+tab", "ctrl+shift+t", "f5", "enter" (optionally in a
    specific app, which is brought to the front first).

    Args:
        keys: Keys joined with +, e.g. "ctrl+c", "win+shift+s".
        app: Optional window to send them to.
    """
    if app:
        w = find_window(app)
        if not w:
            return f"No open window matches '{app}'."
        _focus(w[0]); time.sleep(0.2)
    try:
        _tap(*[_vk(k) for k in keys.split("+")])
    except ValueError as e:
        return str(e)
    return f"Pressed {keys}."


@tool(tier=Tier.CONFIRM, confirm=lambda a: f"Type \"{a.get('text', '')[:80]}\" into "
      f"{a.get('app') or 'the active window'}", scope=_keys_scope)
def type_text(text: str, app: str = "", press_enter: bool = False) -> str:
    """Type text into the active window (or an app brought to the front), as if on the keyboard: a search box,
    a message, a document.

    Args:
        text: What to type.
        app: Optional window to type into.
        press_enter: Press Enter afterwards.
    """
    if app:
        w = find_window(app)
        if not w:
            return f"No open window matches '{app}'."
        _focus(w[0]); time.sleep(0.25)

    class KI(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("ki", KI), ("pad", ctypes.c_byte * 32)]
        _anonymous_ = ("u",)
        _fields_ = [("type", ctypes.c_ulong), ("u", _U)]

    for ch in text:
        if ch == "\n":
            _tap(0x0D); continue
        for flags in (0x0004, 0x0004 | 0x0002):          # KEYEVENTF_UNICODE, then key-up
            i = INPUT(type=1)
            i.ki = KI(0, ord(ch), flags, 0, None)
            user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))
        time.sleep(0.004)
    if press_enter:
        _tap(0x0D)
    return f"Typed {len(text)} characters."


# ------------------------------------------------------------------------------------------- screen & system

@tool()
def take_screenshot(file_name: str = "") -> str:
    """Save a screenshot of the screen to Pictures/Screenshots (to look at the screen yourself, use look_at_screen).

    Args:
        file_name: Optional name.
    """
    import mss
    import mss.tools
    folder = Path.home() / "Pictures" / "Screenshots"
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r'[\\/:*?"<>|]', "_", file_name) if file_name else f"Screenshot {datetime.now():%Y-%m-%d %H%M%S}"
    out = folder / (name if name.lower().endswith(".png") else name + ".png")
    with mss.mss() as s:
        shot = s.grab(s.monitors[1])
        mss.tools.to_png(shot.rgb, shot.size, output=str(out))
    return f"Saved the screenshot to {out}."


SETTINGS_PAGES = {
    "display": "display", "sound": "sound", "bluetooth": "bluetooth", "wifi": "network-wifi",
    "network": "network-status", "battery": "batterysaver", "power": "powersleep", "storage": "storagesense",
    "apps": "appsfeatures", "startup apps": "startupapps", "default apps": "defaultapps", "updates": "windowsupdate",
    "notifications": "notifications", "focus": "quiethours", "night light": "nightlight", "mouse": "mousetouchpad",
    "keyboard": "keyboard", "printers": "printers", "privacy": "privacy", "accounts": "yourinfo",
    "time": "dateandtime", "language": "regionlanguage", "personalization": "personalization",
    "wallpaper": "personalization-background", "colors": "colors", "themes": "themes", "about": "about",
    "vpn": "network-vpn", "hotspot": "network-mobilehotspot", "airplane mode": "network-airplanemode",
    "microphone": "privacy-microphone", "camera": "privacy-webcam", "gaming": "gaming-gamebar",
}


@tool()
def open_settings(page: str) -> str:
    """Open a Windows Settings page so the user can change it (Bluetooth, Wi-Fi, display, sound, night light,
    storage, updates, startup apps, default apps, privacy, wallpaper...).

    Args:
        page: Which page, e.g. "bluetooth", "wifi", "night light", "storage", "updates".
    """
    key = page.lower().strip()
    slug = SETTINGS_PAGES.get(key) or next((v for k, v in SETTINGS_PAGES.items() if key in k or k in key), "")
    os.startfile(f"ms-settings:{slug}")
    return f"Opened Settings{(' > ' + page) if slug else ''}."


@tool()
def running_programs(sort_by: Literal["memory", "cpu"] = "memory", count: int = 12) -> str:
    """What's running and how much memory/CPU each program uses ("what's slowing my laptop down?").

    Args:
        sort_by: memory or cpu.
        count: How many to list.
    """
    import psutil
    procs: dict[str, list[float]] = {}
    plist = list(psutil.process_iter(["name", "memory_info"]))
    for p in plist:
        try:
            p.cpu_percent(None)
        except Exception:
            pass
    time.sleep(0.6)
    for p in plist:
        try:
            info = getattr(p, "info", None) or {}
            name = (info.get("name") or p.name() or "?").removesuffix(".exe")
            mi = info.get("memory_info") or p.memory_info()
            m = mi.rss / 2**20
            c = p.cpu_percent(None) / psutil.cpu_count()
        except Exception:
            continue
        agg = procs.setdefault(name, [0.0, 0.0, 0])
        agg[0] += m; agg[1] += c; agg[2] += 1
    rows = sorted(procs.items(), key=lambda kv: kv[1][0 if sort_by == "memory" else 1], reverse=True)[:count]
    return "\n".join(f"{n:28} {m:7.0f} MB  {c:5.1f}% CPU" + (f"  ({k} processes)" if k > 1 else "")
                     for n, (m, c, k) in rows)
