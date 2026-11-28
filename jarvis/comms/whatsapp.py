"""WhatsApp Desktop: open a chat, send a message, start a voice or video call.

Uses WhatsApp's own whatsapp:// links to open the right chat with the text filled in, then presses
Enter (messages) or clicks the call button through Windows UI Automation (calls). Only your own account,
at human pace: no bulk messaging.
"""

from __future__ import annotations

import logging
import os
import re
import time
from urllib.parse import quote

log = logging.getLogger(__name__)


def chat_url(number: str, text: str = "") -> str:
    url = f"whatsapp://send?phone={number}"
    return url + (f"&text={quote(text)}" if text else "")


def _window():
    import win32gui
    found = []

    def check(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd).strip() == "WhatsApp":
            found.append(hwnd)
    win32gui.EnumWindows(check, None)
    return found[0] if found else None


def _focus(hwnd) -> None:
    import win32api
    import win32con
    import win32gui
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)  # lets us take the foreground
    win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
    win32gui.SetForegroundWindow(hwnd)


def open_chat(number: str, text: str = "", wait: float = 12.0) -> int | None:
    """Open the chat (with text typed in, not sent). Returns the WhatsApp window handle once it's there."""
    os.startfile(chat_url(number, text))
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        hwnd = _window()
        if hwnd:
            time.sleep(2.0)  # let the chat load and the draft appear
            return hwnd
        time.sleep(0.3)
    return None


def send_message(number: str, text: str) -> str:
    import win32api
    import win32con
    hwnd = open_chat(number, text)
    if not hwnd:
        return "WhatsApp didn't open. Is WhatsApp Desktop installed and signed in?"
    _focus(hwnd)
    time.sleep(0.4)
    win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
    win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)
    return "sent"


CALL_NAMES = {False: re.compile(r"^(voice call|audio call|call)$", re.I), True: re.compile(r"^video call$", re.I)}


def call(number: str, video: bool = False) -> str:
    hwnd = open_chat(number)
    if not hwnd:
        return "WhatsApp didn't open. Is WhatsApp Desktop installed and signed in?"
    _focus(hwnd)
    try:
        from pywinauto import Desktop
        win = Desktop(backend="uia").window(handle=hwnd)
        pattern = CALL_NAMES[video]
        for _ in range(10):
            for btn in win.descendants(control_type="Button"):
                name = (btn.window_text() or "").strip()
                if pattern.match(name):
                    btn.click_input()
                    return "calling"
            time.sleep(0.5)
    except Exception as e:
        log.warning("WhatsApp call button: %s", e)
    return "The chat is open, but I couldn't find the call button. You can tap call yourself."
