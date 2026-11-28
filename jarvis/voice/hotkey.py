"""A global hotkey (default Ctrl+Alt+J) that wakes JARVIS from any app, via Windows' RegisterHotKey."""

from __future__ import annotations

import logging
import threading
from typing import Callable

log = logging.getLogger(__name__)

MODS = {"ctrl": 0x0002, "control": 0x0002, "alt": 0x0001, "shift": 0x0004, "win": 0x0008}
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312


def parse(combo: str) -> tuple[int, int]:
    """'ctrl+alt+j' -> (modifier flags, virtual-key code)."""
    *mods, key = [p.strip().lower() for p in combo.split("+")]
    flags = MOD_NOREPEAT
    for m in mods:
        if m not in MODS:
            raise ValueError(f"unknown modifier '{m}' in hotkey '{combo}'")
        flags |= MODS[m]
    if len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    elif key == "space":
        vk = 0x20
    else:
        raise ValueError(f"unsupported key '{key}' in hotkey '{combo}'")
    return flags, vk


def start(combo: str, on_press: Callable[[], None]) -> bool:
    """Listen for the hotkey on a background thread. Returns False if it couldn't be registered."""
    try:
        flags, vk = parse(combo)
    except ValueError as e:
        log.warning("%s", e)
        return False
    ok = threading.Event()
    failed = threading.Event()

    def loop() -> None:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        if not user32.RegisterHotKey(None, 1, flags, vk):
            log.warning("hotkey %s is already used by another app", combo)
            failed.set()
            return
        ok.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY:
                try:
                    on_press()
                except Exception:
                    log.exception("hotkey handler failed")

    threading.Thread(target=loop, daemon=True, name="hotkey").start()
    while not (ok.is_set() or failed.is_set()):
        ok.wait(0.05)
    return ok.is_set()
