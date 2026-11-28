"""Developer mode helpers: where projects live, what kind they are, how to check them for errors,
and backups so every file JARVIS changes can be undone."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from jarvis.config import DATA_DIR

SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", "out", ".venv", "venv", "__pycache__",
             ".pytest_cache", ".turbo", ".vercel", "coverage", ".cache", ".idea", ".vscode"}
CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".json", ".css", ".scss", ".html", ".vue",
            ".svelte", ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".cs", ".php", ".rb", ".md", ".toml", ".yaml", ".yml"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BACKUP_DIR = DATA_DIR / "backups"

PROJECTS_ROOT = Path.home() / "Projects"   # set from config by load_tools
EDITOR = "antigravity"

EDITORS = {
    "antigravity": ["antigravity-ide", str(Path(os.environ.get("LOCALAPPDATA", "")) /
                                           "Programs/Antigravity IDE/bin/antigravity-ide.cmd")],
    "vscode": ["code", str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Microsoft VS Code/bin/code.cmd")],
    "cursor": ["cursor", str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/cursor/resources/app/bin/cursor.cmd")],
}


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:60] or "project"


def resolve(path: str) -> Path:
    """Expand ~ and make relative paths relative to the projects folder."""
    p = Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))
    return (p if p.is_absolute() else PROJECTS_ROOT / p).resolve()


def project_root(path: Path) -> Path:
    """The project a file belongs to: the nearest folder with a marker file, else the file's folder."""
    p = path if path.is_dir() else path.parent
    for d in [p, *p.parents]:
        if any((d / m).exists() for m in (".git", "package.json", "pyproject.toml", "requirements.txt", "PLAN.md")):
            return d
        if d == PROJECTS_ROOT or d.parent == d:
            break
    return p


def inside_projects(path: Path) -> bool:
    try:
        path.resolve().relative_to(PROJECTS_ROOT.resolve())
        return True
    except ValueError:
        return False


def find_editor(name: str = "") -> str | None:
    name = (name or EDITOR).lower().replace(" ", "")
    for candidate in EDITORS.get(name, [name]):
        found = shutil.which(candidate) or (candidate if Path(candidate).exists() else None)
        if found:
            return found
    return None


def open_editor(folder: Path, editor: str = "") -> str:
    exe = find_editor(editor)
    if not exe:
        return f"Couldn't find the editor '{editor or EDITOR}'. Set dev.editor in config.yaml."
    cmd = ["cmd", "/c", exe, str(folder)] if exe.lower().endswith((".cmd", ".bat")) else [exe, str(folder)]
    subprocess.Popen(cmd, creationflags=NO_WINDOW, cwd=str(folder))
    return f"Opened {folder} in {Path(exe).stem.replace('-ide', '').title()}."


# ---------------------------------------------------------------- running things

def run(cmd: str, cwd: Path, timeout: int = 180) -> tuple[int, str]:
    """Run a shell command; returns (exit code, combined output, trimmed to the end)."""
    try:
        p = subprocess.run(cmd, cwd=str(cwd), shell=True, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                           env={**os.environ, "FORCE_COLOR": "0", "CI": "1", "NO_COLOR": "1"})
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, _tail(out)
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return -1, _tail(out) + f"\n[timed out after {timeout}s]"


def _tail(text: str, limit: int = 8000) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", text).strip()
    return text if len(text) <= limit else "…(earlier output cut)…\n" + text[-limit:]


# Commands that are never run, whatever anyone says.
DANGEROUS = re.compile(
    r"(\bformat\s+[a-z]:|\bdiskpart\b|\bcipher\s+/w|\bbcdedit\b|\breg\s+delete\b|\bshutdown\b|"
    r"\brm\s+-[a-z]*r[a-z]*f?\s+(/|~|[a-z]:\\?\s*$)|\b(rd|rmdir)\s+/s\s+/q\s+[a-z]:\\?\s*$|"
    r"\bdel\s+/[sfq].*\s[a-z]:\\\*|Remove-Item\s+.*-Recurse.*\s[a-z]:\\\s*$|\bmkfs\b|:\(\)\s*\{)", re.I)


# ---------------------------------------------------------------- project checks

@dataclass
class CheckResult:
    project: Path
    kind: str
    commands: list[str] = field(default_factory=list)
    ok: bool = True
    output: str = ""
    errors: list[str] = field(default_factory=list)   # one line per error, for comparing runs


def detect(root: Path) -> str:
    if (root / "package.json").exists():
        return "node"
    if any((root / f).exists() for f in ("pyproject.toml", "requirements.txt", "setup.py")) or list(root.glob("*.py")):
        return "python"
    return "unknown"


def check_commands(root: Path, full: bool = False) -> list[str]:
    kind = detect(root)
    cmds: list[str] = []
    if kind == "node":
        try:
            scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {})
        except (OSError, ValueError):
            scripts = {}
        if (root / "tsconfig.json").exists():
            cmds.append("npx --no-install tsc --noEmit --pretty false")
        if "lint" in scripts:
            cmds.append("npm run lint --silent")
        if full and "build" in scripts:
            cmds.append("npm run build --silent")
        if full and "test" in scripts and "no test specified" not in scripts["test"]:
            cmds.append("npm test --silent")
    elif kind == "python":
        py = _python_for(root)
        # -f: always recompile. Without it compileall trusts timestamps to the second and misses quick re-saves.
        cmds.append(f'"{py}" -m compileall -f -q -x "(\\.venv|venv|node_modules|\\.git)" .')
        if full and (any(root.glob("test*")) or any(root.glob("tests/*.py"))):
            cmds.append(f'"{py}" -m pytest -q -x --no-header')
    return cmds


def _python_for(root: Path) -> str:
    for v in (".venv", "venv"):
        p = root / v / "Scripts" / "python.exe"
        if p.exists():
            return str(p)
    return shutil.which("python") or "python"


ERROR_LINE = re.compile(r"(error|Error|ERROR|failed|FAILED|Traceback|SyntaxError|✖|×)")


def check(root: Path, full: bool = False, timeout: int = 240) -> CheckResult:
    res = CheckResult(project=root, kind=detect(root), commands=check_commands(root, full))
    if not res.commands:
        res.output = "No checks known for this project (no package.json with TypeScript/lint, no Python files)."
        return res
    parts = []
    for cmd in res.commands:
        code, out = run(cmd, root, timeout)
        parts.append(f"$ {cmd}\n(exit {code})\n{out or '(no output)'}")
        if code != 0:
            res.ok = False
            res.errors += [l.strip() for l in out.splitlines() if ERROR_LINE.search(l)][:50]
    res.output = "\n\n".join(parts)
    return res


# ---------------------------------------------------------------- backups / undo

class EditLog:
    """Keeps a copy of every file before JARVIS changes it, so `undo` can put things back."""

    def __init__(self) -> None:
        self.session = time.strftime("%Y%m%d-%H%M%S")
        self.changes: list[tuple[Path, Path | None]] = []   # (file, backup copy or None if JARVIS created it)

    def before_change(self, path: Path) -> None:
        if any(p == path for p, _ in self.changes):
            return  # keep the original from the first change
        if path.exists():
            dest = BACKUP_DIR / self.session / path.drive.rstrip(":") / path.relative_to(path.anchor)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            self.changes.append((path, dest))
        else:
            self.changes.append((path, None))

    def undo(self, root: Path | None = None) -> list[str]:
        done, keep = [], []
        for path, backup in reversed(self.changes):
            if root is not None and root not in path.parents:
                keep.append((path, backup))
                continue
            if backup is None:
                path.unlink(missing_ok=True)
                done.append(f"removed {path}")
            else:
                shutil.copy2(backup, path)
                done.append(f"restored {path}")
        self.changes = list(reversed(keep))
        return done


EDITS = EditLog()
