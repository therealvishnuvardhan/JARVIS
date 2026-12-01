"""Developer mode tools: start projects, open editors, read/write/edit code, run commands and checks,
watch a project for errors, and undo JARVIS's edits.

Safety:
- Creating a new project folder is safe. Changing existing files needs a "yes" once per project per
  conversation, and every changed file is backed up first (undo_edits puts them back).
- Commands always ask first (the exact command is shown), and destructive ones are refused outright.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jarvis.dev import projects as P
from jarvis.dev import watcher as W
from jarvis.tools.registry import Tier, tool

MAX_READ_BYTES = 400_000
WATCH_INTERVAL = 4.0  # set from config


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(P.PROJECTS_ROOT))
    except ValueError:
        return str(path)


# ---------------------------------------------------------------- permission helpers

def _project_scope(verb: str, key: str = "path"):
    def scope(args: dict[str, Any]) -> tuple[str, str]:
        root = P.project_root(P.resolve(args[key]))
        return f"{verb}:{str(root).lower()}", f"Let me {verb} files in {root.name} ({root}) for this conversation"
    return scope


def _edit_tier(args: dict[str, Any]) -> Tier:
    from jarvis.tools.selfdev import is_protected
    return Tier.BLOCKED if is_protected(P.resolve(args["path"])) else Tier.CONFIRM


def _write_tier(args: dict[str, Any]) -> Tier:
    path = P.resolve(args["path"])
    from jarvis.tools.selfdev import is_protected
    if is_protected(path):
        return Tier.BLOCKED
    # New files inside the projects folder are harmless; overwriting anything, or writing elsewhere, asks.
    return Tier.SAFE if (P.inside_projects(path) and not path.exists()) else Tier.CONFIRM


def _command_tier(args: dict[str, Any]) -> Tier:
    return Tier.BLOCKED if P.DANGEROUS.search(args.get("command", "")) else Tier.CONFIRM


def _command_scope(args: dict[str, Any]) -> tuple[str, str]:
    cwd = P.resolve(args.get("cwd") or ".")
    cmd = args["command"].strip()
    return f"run:{str(cwd).lower()}:{cmd.lower()}", f"Run `{cmd}` in {cwd}"


# ---------------------------------------------------------------- projects

@tool()
def start_project(name: str, description: str, plan_markdown: str, stack: str = "", open_editor: bool = True) -> str:
    """Start a new coding project: creates a folder in the projects directory with PLAN.md (the implementation
    plan), README.md and AGENTS.md (a brief that AI coding agents in the editor read), runs git init, and opens
    it in the user's editor (Antigravity by default). Write a real, specific plan first.

    Args:
        name: Short project name, e.g. "face attendance".
        description: One or two sentences on what it does.
        plan_markdown: The full implementation plan in Markdown: goal, features, tech stack with reasons,
            folder structure, phased steps with clear "done when" checks, risks, and the first three tasks.
        stack: Main technologies, e.g. "Next.js, FastAPI, PostgreSQL".
        open_editor: Open the project in the editor afterwards.
    """
    root = P.PROJECTS_ROOT / P.slug(name)
    if root.exists() and any(root.iterdir()):
        return f"A project folder already exists at {root}. Pick another name, or open it with open_in_editor."
    root.mkdir(parents=True, exist_ok=True)
    title = name.strip().title()
    (root / "PLAN.md").write_text(plan_markdown.strip() + "\n", encoding="utf-8")
    (root / "README.md").write_text(f"# {title}\n\n{description.strip()}\n\n"
                                    f"{'**Stack:** ' + stack + chr(10) + chr(10) if stack else ''}"
                                    "See [PLAN.md](PLAN.md) for the implementation plan.\n", encoding="utf-8")
    (root / "AGENTS.md").write_text(
        f"# {title}: brief for AI coding agents\n\n{description.strip()}\n\n"
        f"{'Stack: ' + stack + chr(10) + chr(10) if stack else ''}"
        "Follow PLAN.md. Work phase by phase, keep each change small and runnable, and tick off the\n"
        "\"done when\" checks before moving on. Ask before adding big dependencies.\n", encoding="utf-8")
    (root / ".gitignore").write_text("node_modules/\n.venv/\nvenv/\n__pycache__/\n.env\n.env.*\ndist/\nbuild/\n.next/\n",
                                     encoding="utf-8")
    code, out = P.run("git init -q && git add -A && git commit -q -m \"Project plan from JARVIS\"", root, 30)
    git = "git repository created" if code == 0 else "git init skipped (is git installed?)"
    opened = P.open_editor(root) if open_editor else "not opened"
    return f"Created {root} with PLAN.md, README.md and AGENTS.md; {git}. {opened}"


@tool()
def open_in_editor(path: str, editor: str = "") -> str:
    """Open a project folder or file in a code editor.

    Args:
        path: Folder or file. A bare name means a folder in the projects directory.
        editor: antigravity, vscode or cursor. Empty means the user's default editor.
    """
    p = P.resolve(path)
    if not p.exists():
        return f"{p} doesn't exist. Use list_projects to see what's there."
    return P.open_editor(p, editor)


@tool()
def list_projects() -> str:
    """List the user's projects (folders in the projects directory), most recently changed first."""
    root = P.PROJECTS_ROOT
    if not root.exists():
        return f"The projects folder {root} doesn't exist yet."
    rows = []
    for d in sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)[:40]:
        rows.append(f"{d.name}  ({P.detect(d)})")
    return f"Projects in {root}:\n" + ("\n".join(rows) or "(none yet)")


@tool()
def project_files(path: str, max_files: int = 300) -> str:
    """List a project's source files (skips node_modules, .git, build output), so you can find what to read.

    Args:
        path: Project folder (a bare name means a folder in the projects directory).
        max_files: Stop after this many.
    """
    root = P.resolve(path)
    if not root.is_dir():
        return f"{root} isn't a folder."
    out = []
    for f in sorted(root.rglob("*")):
        if any(part in P.SKIP_DIRS for part in f.relative_to(root).parts):
            continue
        if f.is_file():
            out.append(str(f.relative_to(root)).replace("\\", "/"))
            if len(out) >= max_files:
                out.append("…(more files not shown)")
                break
    return f"{root}:\n" + "\n".join(out)


# ---------------------------------------------------------------- files

@tool()
def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> str:
    """Read a text file with line numbers.

    Args:
        path: File path (relative paths are inside the projects directory).
        start_line: First line to show (1-based).
        max_lines: How many lines to show.
    """
    p = P.resolve(path)
    from jarvis.tools.selfdev import is_protected
    if is_protected(p):
        return "That's private (API keys, logins, voiceprints, memory). I don't read it."
    if not p.is_file():
        return f"{p} isn't a file."
    if p.stat().st_size > MAX_READ_BYTES:
        return f"{p} is too large to read whole ({p.stat().st_size // 1024} KB). Use start_line/max_lines."
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return f"{p} isn't a text file."
    start = max(1, start_line)
    chunk = lines[start - 1:start - 1 + max_lines]
    body = "\n".join(f"{i:>5}  {l}" for i, l in enumerate(chunk, start))
    more = f"\n…({len(lines) - (start - 1 + len(chunk))} more lines)" if start - 1 + len(chunk) < len(lines) else ""
    return f"{p} ({len(lines)} lines)\n{body}{more}"


@tool(tier=_write_tier, confirm="Write {path}", scope=_project_scope("edit"))
def write_file(path: str, content: str) -> str:
    """Create a file, or replace a whole file. Prefer edit_file for changes to existing files.

    Args:
        path: File path (relative paths are inside the projects directory).
        content: The complete file content.
    """
    p = P.resolve(path)
    P.EDITS.before_change(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"Wrote {p} ({len(content.splitlines())} lines)."


@tool(tier=_edit_tier, confirm="Edit {path}", scope=_project_scope("edit"))
def edit_file(path: str, old_text: str, new_text: str) -> str:
    """Change part of a file: replaces old_text (which must appear exactly once) with new_text.
    Read the file first and copy old_text exactly, including indentation.

    Args:
        path: File path (relative paths are inside the projects directory).
        old_text: The exact text to replace, with enough surrounding lines to be unique.
        new_text: The replacement text.
    """
    p = P.resolve(path)
    if not p.is_file():
        return f"Error: {p} doesn't exist."
    text = p.read_text(encoding="utf-8")
    n = text.count(old_text)
    if n != 1:
        return (f"Error: old_text appears {n} times in {p.name}; it must appear exactly once. "
                "Read the file again and include more surrounding lines.")
    P.EDITS.before_change(p)
    p.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
    return f"Edited {p}."


@tool(tier=Tier.CONFIRM, confirm="Undo JARVIS's file changes in {project}")
def undo_edits(project: str = "") -> str:
    """Undo every file change JARVIS made this session (restores backups, removes files it created).

    Args:
        project: Only undo changes in this project folder. Empty means all projects.
    """
    root = P.resolve(project) if project else None
    done = P.EDITS.undo(root)
    return "\n".join(done) if done else "There were no JARVIS edits to undo."


# ---------------------------------------------------------------- commands and checks

@tool(tier=_command_tier, confirm="Run `{command}` in {cwd}", scope=_command_scope)
def run_command(command: str, cwd: str, timeout_seconds: int = 180) -> str:
    """Run a shell command (Windows cmd) in a folder and return its output, e.g. "npm install", "npm run dev",
    "pip install -r requirements.txt", "git status". Long-running servers will be stopped at the timeout.

    Args:
        command: The command line.
        cwd: Folder to run it in (a bare name means a folder in the projects directory).
        timeout_seconds: Stop after this long (max 900).
    """
    folder = P.resolve(cwd)
    if not folder.is_dir():
        return f"{folder} isn't a folder."
    code, out = P.run(command, folder, max(5, min(timeout_seconds, 900)))
    return f"exit code {code}\n{out or '(no output)'}"


@tool(tier=Tier.CONFIRM, confirm="Check {path} for errors", scope=_project_scope("check"))
def check_project(path: str, full: bool = False) -> str:
    """Check a project for errors: type checks and lint (TypeScript/JavaScript) or a compile check (Python).
    With full=True also runs the build and tests. Use this before and after fixing errors.

    Args:
        path: Project folder (a bare name means a folder in the projects directory).
        full: Also run the build and tests (slower).
    """
    root = P.project_root(P.resolve(path))
    res = P.check(root, full=full)
    status = "No errors found." if res.ok else f"Found problems ({len(res.errors)} error lines)."
    return f"{root} ({res.kind}): {status}\n\n{res.output}"


@tool(tier=Tier.CONFIRM, confirm="Watch {path} for errors while you work", scope=_project_scope("check"))
def watch_project(path: str) -> str:
    """Watch a project in the background: whenever the user saves a file, re-check it, and alert them (by voice)
    if new errors appear. Use when they say they're starting work on a project.

    Args:
        path: Project folder (a bare name means a folder in the projects directory).
    """
    root = P.project_root(P.resolve(path))
    if not root.is_dir():
        return f"{root} isn't a folder."
    w = W.watch(root, WATCH_INTERVAL)
    if w.thread.is_alive():
        return f"Already watching {root.name}."
    res = w.start()
    if not res.commands:
        W.unwatch(root)
        return f"I don't know how to check {root.name} (no TypeScript, lint script or Python files), so I'm not watching it."
    base = "currently clean" if res.ok else f"{len(res.errors)} existing error lines (I'll only alert on new ones)"
    return f"Watching {root.name}: {base}. Checks: {', '.join(res.commands)}."


@tool()
def stop_watching(path: str = "") -> str:
    """Stop watching a project for errors (or all projects).

    Args:
        path: Project folder. Empty means stop all watchers.
    """
    stopped = W.unwatch(P.project_root(P.resolve(path)) if path else None)
    return f"Stopped watching {', '.join(stopped)}." if stopped else "I wasn't watching anything."
