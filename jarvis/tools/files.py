"""File tools: find, list and open files and folders."""

from __future__ import annotations

import fnmatch
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from jarvis.tools.registry import Tier, tool

# Set by jarvis.tools.load_tools() from config.yaml
SEARCH_ROOTS: list[str] = []

SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "appdata", "$recycle.bin",
             "system volume information", "windows", "program files", "program files (x86)", ".cache"}
RISKY_EXTENSIONS = {".exe", ".bat", ".cmd", ".ps1", ".msi", ".vbs", ".js", ".jse", ".wsf", ".jar", ".scr",
                    ".com", ".py", ".reg", ".lnk", ".hta", ".cpl"}
SEARCH_SECONDS = 6.0


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


@tool()
def find_files(query: str, folder: str = "", max_results: int = 15) -> str:
    """Search for files and folders by name across the user's main folders (Desktop, Documents, Downloads, ...).
    Results are newest first.

    Args:
        query: Part of the name (case-insensitive), or a wildcard pattern like "*.pdf" or "resume*".
        folder: Optional folder to search instead of the default locations.
        max_results: Maximum number of results.
    """
    roots = [folder] if folder else SEARCH_ROOTS
    q = query.lower()
    is_glob = any(c in q for c in "*?[")
    hits: list[tuple[float, str]] = []
    deadline = time.monotonic() + SEARCH_SECONDS
    timed_out = False
    seen: set[str] = set()
    for root in roots:
        root = os.path.expanduser(root)
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if time.monotonic() > deadline:
                timed_out = True
                break
            dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for name in dirnames + filenames:
                low = name.lower()
                if fnmatch.fnmatch(low, q) if is_glob else q in low:
                    full = os.path.normpath(os.path.join(dirpath, name))
                    if full in seen:
                        continue
                    seen.add(full)
                    try:
                        hits.append((os.path.getmtime(full), full))
                    except OSError:
                        pass
    if not hits:
        return f"No files matching '{query}'." + (" (search stopped early, try a specific folder)" if timed_out else "")
    hits.sort(reverse=True)
    lines = [f"{datetime.fromtimestamp(m):%Y-%m-%d %H:%M}  {p}" for m, p in hits[:max_results]]
    extra = f"\n...and {len(hits) - max_results} more." if len(hits) > max_results else ""
    note = "\n(search stopped early; results may be incomplete)" if timed_out else ""
    return "\n".join(lines) + extra + note


@tool()
def list_folder(path: str) -> str:
    """List what's inside a folder.

    Args:
        path: Folder path, e.g. "~/Downloads" or "E:/Projects".
    """
    p = Path(os.path.expanduser(path))
    if not p.is_dir():
        return f"'{path}' is not a folder."
    entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
    lines = []
    for e in entries[:100]:
        try:
            lines.append(f"[folder] {e.name}" if e.is_dir() else f"{e.name}  ({_fmt_size(e.stat().st_size)})")
        except OSError:
            continue
    more = f"\n...and {len(entries) - 100} more." if len(entries) > 100 else ""
    return ("\n".join(lines) or "The folder is empty.") + more


def _open_tier(args: dict[str, Any]) -> Tier:
    ext = os.path.splitext(str(args.get("path", "")))[1].lower()
    return Tier.CONFIRM if ext in RISKY_EXTENSIONS else Tier.SAFE


@tool(tier=_open_tier, confirm="Open/run {path}")
def open_path(path: str) -> str:
    """Open a file with its default app (PDF, image, document, video...) or open a folder in File Explorer.

    Args:
        path: Full path to the file or folder.
    """
    full = os.path.expanduser(path)
    if not os.path.exists(full):
        return f"'{path}' doesn't exist."
    os.startfile(full)
    return f"Opened {full}."
