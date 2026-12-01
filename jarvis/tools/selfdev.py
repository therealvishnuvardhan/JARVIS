"""Self-upgrade: JARVIS changes its own code when asked ("add a feature that...", "change how you...").

Workflow (the brain follows it): jarvis_codebase -> read_file the relevant modules -> small edit_file changes
(asks permission once: "Let me edit files in JARVIS") -> apply_self_update. That runs the full test suite:
if anything fails, every edit is undone automatically; if all pass, JARVIS restarts itself on the new code.
Secrets (.env, Google login, voiceprints, memory) can never be read or changed this way.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Callable

from jarvis.config import ROOT
from jarvis.dev import projects as P
from jarvis.events import bus
from jarvis.log import audit
from jarvis.tools.registry import Tier, tool

RESTART: Callable[[], None] = lambda: None   # main.py sets this (restart in the background)
PROTECTED = (ROOT / ".env", ROOT / "data")    # secrets and personal data: never touched by self-upgrades


def is_protected(path: Path) -> bool:
    p = path.resolve()
    return any(p == q.resolve() or q.resolve() in p.parents for q in PROTECTED)


@tool()
def jarvis_codebase() -> str:
    """A map of JARVIS's own source code (each module and what it does), to plan a change to yourself.
    Then read the files you need with read_file, edit them with edit_file, and finish with apply_self_update."""
    rows = [f"JARVIS lives in {ROOT}. Tests: {ROOT / 'tests'}. Never edit .env or data/."]
    for f in sorted((ROOT / "jarvis").rglob("*.py")):
        if "node_modules" in f.parts:
            continue
        try:
            doc = (ast.get_docstring(ast.parse(f.read_text(encoding="utf-8"))) or "").strip().splitlines()
        except (SyntaxError, UnicodeDecodeError):
            doc = []
        lines = sum(1 for _ in f.open(encoding="utf-8"))
        rows.append(f"{f.relative_to(ROOT)} ({lines} lines): {doc[0] if doc else ''}")
    rows.append("HUD: jarvis/hud/static/index.html (one file: CSS, panels, WebGL reactor, workspace).")
    rows.append("Settings: config.yaml (prefer change_setting / customize_hud for simple preference changes).")
    return "\n".join(rows)


@tool(tier=Tier.CONFIRM, confirm="Test and apply my own code update ({summary}), then restart myself")
def apply_self_update(summary: str) -> str:
    """After editing JARVIS's own code: run the full test suite. If every test passes, JARVIS restarts itself
    to load the new code; if anything fails, all edits to JARVIS are undone automatically.

    Args:
        summary: One line describing what you changed.
    """
    py = Path(sys.executable)
    py = py.with_name("python.exe") if py.name.lower() == "pythonw.exe" else py
    r = subprocess.run([str(py), "-m", "pytest", "-q", "-x", "--no-header", "-p", "no:cacheprovider"], cwd=str(ROOT),
                       capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tail = (r.stdout + r.stderr).strip().splitlines()[-25:]
    if r.returncode != 0:
        undone = P.EDITS.undo(ROOT)
        audit("self_update_failed", summary=summary, undone=len(undone))
        return ("Tests FAILED, so I rolled back all my edits:\n" + "\n".join(undone) +
                "\n\nTest output:\n" + "\n".join(tail))
    audit("self_update", summary=summary)
    bus.emit("notice", text=f"Self-update: {summary}")
    RESTART()
    return f"All tests passed ({tail[-1] if tail else 'ok'}). Restarting in a few seconds to load the new code."
