"""App tools: open, close and list applications; open websites."""

from __future__ import annotations

import difflib
import json
import os
import shutil
import subprocess
import time
import webbrowser
from functools import lru_cache
from urllib.parse import urlparse

import psutil

from jarvis.tools.registry import Tier, tool

# Set by jarvis.tools.load_tools() from config.yaml
APP_ALIASES: dict[str, str] = {}

# Never close these, whatever the request.
PROTECTED = {"system", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe",
             "svchost.exe", "dwm.exe", "explorer.exe", "python.exe", "pythonw.exe", "py.exe"}


# ---------------------------------------------------------------- Start menu lookup

@lru_cache(maxsize=1)
def _start_apps() -> tuple[tuple[str, str], ...]:
    """(name, AppID) for every app in the Start menu, including Store apps."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"],
        capture_output=True, text=True, timeout=20,
    )
    try:
        data = json.loads(out.stdout or "[]")
    except json.JSONDecodeError:
        return ()
    if isinstance(data, dict):
        data = [data]
    return tuple((d["Name"], d["AppID"]) for d in data if d.get("Name") and d.get("AppID"))


def _match_start_app(query: str) -> tuple[str, str] | None:
    q = query.lower().strip()
    apps = _start_apps()
    for name, app_id in apps:
        if name.lower() == q:
            return name, app_id
    starts = [a for a in apps if a[0].lower().startswith(q)]
    if starts:
        return min(starts, key=lambda a: len(a[0]))
    contains = [a for a in apps if q in a[0].lower()]
    if contains:
        return min(contains, key=lambda a: len(a[0]))
    close = difflib.get_close_matches(q, [a[0].lower() for a in apps], n=1, cutoff=0.75)
    if close:
        return next(a for a in apps if a[0].lower() == close[0])
    return None


def _launch(target: str) -> None:
    if target.endswith(":") or "://" in target or os.path.exists(target):
        os.startfile(target)  # URIs, files, full paths
        return
    exe = shutil.which(target)
    if not exe:
        raise FileNotFoundError(target)
    subprocess.Popen([exe], creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                     cwd=os.path.expanduser("~"))


@tool()
def open_app(name: str) -> str:
    """Open (launch) an application installed on this PC, e.g. Chrome, Spotify, Antigravity, VS Code, Notepad.

    Args:
        name: The app's name as the user said it.
    """
    key = name.lower().strip()
    if key in APP_ALIASES:
        try:
            _launch(APP_ALIASES[key])
            return f"Opened {name}."
        except (FileNotFoundError, OSError):
            pass  # fall through to the Start menu
    match = _match_start_app(key)
    if match:
        app_name, app_id = match
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
        return f"Opened {app_name}."
    try:
        _launch(key)
        return f"Opened {name}."
    except (FileNotFoundError, OSError):
        return f"Couldn't find an app called '{name}'. It may not be installed, or it may have a different name."


# ---------------------------------------------------------------- closing and listing

def _visible_windows() -> list[tuple[int, int, str]]:
    """(hwnd, pid, title) for visible top-level windows with a title."""
    import win32gui
    import win32process

    found: list[tuple[int, int, str]] = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title.strip():
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                found.append((hwnd, pid, title))
        return True

    win32gui.EnumWindows(cb, None)
    return found


def _matching_processes(name: str) -> list[psutil.Process]:
    key = name.lower().strip()
    alias = APP_ALIASES.get(key)
    targets = {key.replace(" ", "")}
    if alias and not alias.endswith(":"):
        targets.add(os.path.splitext(os.path.basename(alias))[0].lower())
    procs = []
    for p in psutil.process_iter(["name", "pid"]):
        pname = (p.info["name"] or "").lower()
        if pname in PROTECTED or p.info["pid"] == os.getpid():
            continue
        stem = os.path.splitext(pname)[0]
        if any(t == stem or (len(t) >= 4 and t in stem) for t in targets):
            procs.append(p)
    return procs


@tool(tier=Tier.CONFIRM, confirm="Close {name}")
def close_app(name: str, force: bool = False) -> str:
    """Close a running application. Asks the app to close normally (so it can prompt to save work).

    Args:
        name: The app's name, e.g. "chrome" or "notepad".
        force: Kill the process immediately if it doesn't close. Unsaved work will be lost.
    """
    import win32con
    import win32gui

    procs = _matching_processes(name)
    if not procs:
        return f"No running app matching '{name}'."
    pids = {p.pid for p in procs}
    for hwnd, pid, _ in _visible_windows():
        if pid in pids:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    _, alive = psutil.wait_procs(procs, timeout=3)
    if alive and force:
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(alive, timeout=3)
    if not alive:
        return f"Closed {name}."
    if force:
        return f"Some {name} processes could not be stopped."
    return (f"Asked {name} to close; {len(alive)} process(es) are still running "
            "(it may be showing a save prompt or running in the background).")


@tool()
def list_open_windows() -> str:
    """List the apps and windows currently open on screen."""
    rows = []
    for _, pid, title in _visible_windows():
        try:
            pname = psutil.Process(pid).name()
        except psutil.Error:
            pname = "?"
        rows.append(f"{pname}: {title}")
    return "\n".join(sorted(set(rows))) or "No windows open."


# ---------------------------------------------------------------- web

@tool()
def open_url(url: str) -> str:
    """Open a website in the default browser. For searches, build a search URL (e.g. https://www.google.com/search?q=...
    or https://www.youtube.com/results?search_query=...).

    Args:
        url: Full http or https URL.
    """
    if urlparse(url).scheme not in ("http", "https"):
        return "Only http and https links can be opened."
    webbrowser.open(url)
    time.sleep(0.2)
    return f"Opened {url}."
