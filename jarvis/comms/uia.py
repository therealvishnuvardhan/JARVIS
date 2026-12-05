"""Fast Windows UI Automation lookups for WhatsApp Desktop's call buttons.

Looking a button up by its exact name is done natively by Windows (~0.1 s). Walking WhatsApp's whole UI tree
(3000+ chat buttons) in Python, as pywinauto does, took over 30 seconds: long enough for the person JARVIS
called to say "hello?" a few times and hang up."""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)
_local = threading.local()
TreeScope_Descendants = 4
UIA_NamePropertyId = 30005
UIA_InvokePatternId = 10000
CALL_NAMES = ("Voice call", "Audio call", "Call")
VIDEO_NAMES = ("Video call",)
END_NAMES = ("End call", "End", "Leave call", "Leave", "Hang up", "End voice call", "Decline")


def _uia():
    """One IUIAutomation per thread (COM objects mustn't cross threads)."""
    if getattr(_local, "uia", None) is None:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation
        _local.uia = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
    return _local.uia


def whatsapp_hwnds() -> list[int]:
    """Visible windows of the WhatsApp Desktop app itself (not WhatsApp Web in a browser tab)."""
    import psutil
    import win32gui
    import win32process
    out = []

    def cb(h, _):
        if not win32gui.IsWindowVisible(h) or not win32gui.GetWindowText(h).strip():
            return
        try:
            _, pid = win32process.GetWindowThreadProcessId(h)
            if "whatsapp" in psutil.Process(pid).name().lower():
                out.append(h)
        except Exception:
            pass
    win32gui.EnumWindows(cb, None)
    return out


def find_button(names: tuple[str, ...]):
    """The first WhatsApp Desktop button with one of these exact names, or None."""
    u = _uia()
    for h in whatsapp_hwnds():
        try:
            root = u.ElementFromHandle(h)
            for n in names:
                el = root.FindFirst(TreeScope_Descendants, u.CreatePropertyCondition(UIA_NamePropertyId, n))
                if el:
                    return el
        except Exception as e:
            log.debug("uia lookup: %s", e)
    return None


def press(el, timeout: float = 2.5) -> bool:
    """Press a button through UI Automation (no mouse movement). Invoke() only returns once the app's click
    handler finishes, and WhatsApp's call button doesn't finish until the call ends, so it runs on a helper
    thread and we carry on after a moment either way."""
    done = threading.Event()
    ok = [False]

    def run() -> None:
        try:
            import comtypes
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            except OSError:
                pass
            from comtypes.gen.UIAutomationClient import IUIAutomationInvokePattern
            el.GetCurrentPattern(UIA_InvokePatternId).QueryInterface(IUIAutomationInvokePattern).Invoke()
            ok[0] = True
        except Exception as e:
            log.debug("uia invoke: %s", e)
        finally:
            done.set()
    threading.Thread(target=run, daemon=True, name="uia-press").start()
    if done.wait(timeout):
        return ok[0]
    return True   # still "inside" the click handler: the press went through (e.g. the call is ringing)


def click_center(el) -> bool:
    """A real mouse click on the element's centre (for buttons that ignore UI Automation's 'invoke')."""
    try:
        import win32api
        import win32con
        r = el.CurrentBoundingRectangle
        x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        win32api.SetCursorPos((x, y))
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return True
    except Exception as e:
        log.debug("uia click: %s", e)
        return False


def call_active() -> bool:
    """Is a WhatsApp call in progress (ringing or connected)? Its end-call button is showing."""
    return find_button(END_NAMES) is not None
