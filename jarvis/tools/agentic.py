"""Advanced agent abilities: write and run Python (CodeAct), search the user's own documents, multi-hop research
with citations across the web and local files, and background tasks/monitors that run on their own."""

from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from jarvis.tools.registry import Tier, tool

CODE_DIR = Path.home() / "Documents" / "JARVIS" / "code"
CFG = None   # set by load_tools
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", re.I)


def _python_exe() -> str:
    exe = Path(sys.executable)
    py = exe.with_name("python.exe")   # pythonw (background mode) has no console output to capture
    return str(py if py.exists() else exe)


# ---------------------------------------------------------------------------------------------- CodeAct

@tool(tier=Tier.CONFIRM, confirm=lambda a: f"Run Python code to {a.get('purpose', 'work this out')}",
      scope=lambda a: ("python", "Run Python code I write, for the rest of this conversation"))
def run_python(code: str, purpose: str, timeout_seconds: int = 90) -> Any:
    """Write and run a Python script on the laptop (CodeAct): exact maths and statistics, data analysis of a
    CSV/Excel file, unit conversions, charts (matplotlib: save as .png), file processing, quick simulations.
    numpy, scipy, cv2 and the standard library are available. The script runs in Documents/JARVIS/code
    (files it saves land there). Print what you need to see. A chart saved as .png comes back so you can see it.

    Args:
        code: The complete Python script.
        purpose: Few words on what it does, e.g. "calculate my loan EMI".
        timeout_seconds: Max run time (up to 600).
    """
    CODE_DIR.mkdir(parents=True, exist_ok=True)
    script = CODE_DIR / f"run_{datetime.now():%Y%m%d_%H%M%S}.py"
    script.write_text(code, encoding="utf-8")
    before = {p: p.stat().st_mtime for p in CODE_DIR.iterdir() if p.is_file()}
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}   # never hand API keys to scripts
    env["MPLBACKEND"] = "Agg"
    t0 = time.monotonic()
    try:
        r = subprocess.run([_python_exe(), "-I", str(script)], cwd=CODE_DIR, env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=min(max(timeout_seconds, 5), 600),
                           creationflags=subprocess.CREATE_NO_WINDOW)
        out, err, code_ = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        out, err, code_ = (e.stdout or "") if isinstance(e.stdout, str) else "", "Timed out.", -1
    took = time.monotonic() - t0
    new = [p for p in CODE_DIR.iterdir() if p.is_file() and p != script and before.get(p) != p.stat().st_mtime]
    text = (f"Exit code {code_} after {took:.1f}s.\n" + (f"Output:\n{out[-6000:]}\n" if out.strip() else "No output.\n")
            + (f"Errors:\n{err[-3000:]}\n" if err.strip() else "")
            + (f"Files created: {', '.join(str(p) for p in new)}" if new else ""))
    png = next((p for p in new if p.suffix.lower() == ".png" and p.stat().st_size < 4_000_000), None)
    if png:
        return {"image_png_b64": base64.b64encode(png.read_bytes()).decode(), "text": text}
    return text


# ---------------------------------------------------------------------------------------------- local docs

@tool()
def search_documents(query: str, max_results: int = 8) -> str:
    """Search INSIDE the user's own documents (PDFs, Word, PowerPoint, notes, Markdown in Desktop, Documents,
    Downloads...) by content, not just file name. Returns matching files with the relevant snippet.
    Follow up with read_pdf/read_file for the full text.

    Args:
        query: What to look for, e.g. "process scheduling round robin" or "internship offer letter".
        max_results: How many files.
    """
    from jarvis import docindex
    n_new, total = docindex.update(budget_seconds=20)   # quick top-up so new files are found
    hits = docindex.search(query, max_results)
    if not hits:
        note = " (the index is still being built in the background; try again in a few minutes)" if total in (0, -1) else ""
        return f"Nothing in your documents matches '{query}'.{note}"
    return "\n\n".join(f"[{i + 1}] {h['title']}\n    {h['path']}\n    …{h['snippet']}…" for i, h in enumerate(hits))


# ---------------------------------------------------------------------------------------------- research

def _research_call(question: str, local: list[dict], depth: str) -> tuple[str, list[tuple[str, str]]]:
    import anthropic
    model = (CFG.smart_model if CFG else "claude-opus-5-5") if depth == "deep" else (CFG.fast_model if CFG else "claude-haiku-5-5")
    client = anthropic.Anthropic()
    local_txt = "\n".join(f"[L{i + 1}] {h['title']} ({h['path']}): …{h['snippet']}…" for i, h in enumerate(local))
    prompt = (f"Research this thoroughly, using several searches and reading the best sources (multi-hop: follow up on "
              f"what you learn). Then write a clear, well-organised answer with the key findings, disagreements "
              f"between sources, and what's uncertain. Cite sources inline as [1], [2]... and end with a "
              f"'Sources:' list of those numbers with title and URL. Don't narrate your searching; the final answer "
              f"is all the user sees.\n\nQuestion: {question}\n"
              + (f"\nRelevant passages from the user's own files (cite as [L1], [L2]...):\n{local_txt}\n" if local else ""))
    messages: list[dict] = [{"role": "user", "content": prompt}]
    tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 16 if depth == "deep" else 8,
              "response_inclusion": "excluded"},
             {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 8 if depth == "deep" else 4}]
    text_parts: list[str] = []
    sources: list[tuple[str, str]] = []

    def collect(obj: Any) -> None:   # every {url, title} in tool results = a source that was read
        if isinstance(obj, dict):
            if isinstance(obj.get("url"), str) and obj["url"].startswith("http"):
                pair = (obj["url"], str(obj.get("title") or obj["url"]))
                if pair[0] not in {u for u, _ in sources}:
                    sources.append(pair)
            for v in obj.values():
                collect(v)
        elif isinstance(obj, list):
            for v in obj:
                collect(v)
    for _ in range(8):   # the server-side search loop may pause; continue it
        r = client.messages.create(model=model, max_tokens=8000, messages=messages, tools=tools)
        for b in r.content:
            if b.type == "text":
                text_parts.append(b.text)
                for c in getattr(b, "citations", None) or []:
                    collect({"url": getattr(c, "url", None), "title": getattr(c, "title", None)})
            else:
                text_parts = []   # text before a tool call is narration; keep only the final answer
                try:
                    collect(b.model_dump())
                except Exception:
                    pass
        if r.stop_reason != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": r.content}]
    return "".join(text_parts).strip(), sources


@tool()
def deep_research(question: str, include_my_files: bool = True, depth: Literal["quick", "deep"] = "deep",
                  save_as: Literal["none", "pdf", "docx", "md"] = "none") -> str:
    """Multi-hop research with citations: searches the web several times (following leads), reads the best
    pages, also checks the user's own documents, and returns a sourced report with a numbered source list.
    For questions that need real research (comparisons, "what's the latest on...", technical deep-dives,
    buying decisions, study topics). Takes 30-90 seconds. Tell the user you're on it first.

    Args:
        question: The research question.
        include_my_files: Also search the user's own documents.
        depth: quick (fast model, fewer searches) or deep (expert model, more searches).
        save_as: Also save the report as a document (pdf/docx/md), or none.
    """
    local = []
    if include_my_files:
        try:
            from jarvis import docindex
            local = docindex.search(question, 5)
        except Exception:
            local = []
    try:
        report, sources = _research_call(question, local, depth)
    except Exception as e:
        return f"Research failed: {e}"
    has_own_list = bool(re.search(r"(?im)^\W*sources\W*$|^\W*sources:", report))
    refs = "\n".join(f"- {t} - {u}" for u, t in sources[:20])
    local_refs = "\n".join(f"[L{i + 1}] {h['title']} - {h['path']}" for i, h in enumerate(local))
    full = (report + ("\n\nPages read:\n" + refs if refs and not has_own_list else "")
            + ("\n\nYour files:\n" + local_refs if local_refs else ""))
    if save_as != "none":
        from jarvis.tools.docs import create_document
        md = report + ("\n\n## Sources\n" + "\n".join(f"{i + 1}. [{t}]({u})" for i, (u, t) in enumerate(sources)) if sources else "")
        full += "\n\n" + create_document(f"Research - {question[:60]}", md, save_as)
    return full[:14000]


# ---------------------------------------------------------------------------------------------- background tasks

@tool()
def schedule_task(instruction: str, when: str = "", every_minutes: float = 0,
                  notify: Literal["always", "on_change"] = "always") -> str:
    """A persistent background job JARVIS runs by itself later or repeatedly, with its tools, and reports back
    by voice and WhatsApp. It remembers its last result, so it can watch for changes. Examples:
    "every morning at 8 tell me my calendar and weather" (when=tomorrow 08:00, every_minutes=1440);
    "watch the price of the iPhone 17 on Amazon and tell me if it drops" (every_minutes=360, notify=on_change);
    "check my site every 30 minutes and tell me if it's down" (every_minutes=30, notify=on_change).
    Actions that need permission are refused in the background (it reports instead). Cancel with
    cancel_reminder, list with list_reminders.

    Args:
        instruction: What to do each time, written as a request to yourself.
        when: First run, ISO local time ("2026-12-02T08:00") or "+N" minutes from now. Default: in a minute.
        every_minutes: Repeat interval (0 = run once). At least 5.
        notify: always (report every run) or on_change (only when something changed or needs attention).
    """
    from datetime import timedelta
    from jarvis.tools import reminders
    try:
        due = (datetime.now() + timedelta(minutes=float(when[1:]))) if when.strip().startswith("+") else \
            datetime.fromisoformat(when.strip()) if when.strip() else datetime.now() + timedelta(minutes=1)
    except ValueError:
        return "I couldn't read that time; use a format like 2026-12-02T08:00 or +30."
    if every_minutes and every_minutes < 5:
        return "The shortest repeat is every 5 minutes."
    item = reminders._add(due, instruction, "task", "none")
    with reminders._lock:
        items = reminders._load()
        for it in items:
            if it["id"] == item["id"]:
                it.update(every_minutes=every_minutes, notify=notify, last_result="")
        reminders._save(items)
    rep = f", then every {every_minutes:g} minutes" if every_minutes else ""
    return (f"Scheduled [{item['id']}]: '{instruction}' first at {reminders._when_text(due)}{rep}; "
            f"I'll report {'only when something changes' if notify == 'on_change' else 'each time'}.")
