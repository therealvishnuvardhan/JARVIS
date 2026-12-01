"""Timers and reminders that JARVIS itself keeps: when one is due, JARVIS wakes up and says it out loud (and it
goes to WhatsApp). Saved in data/reminders.json, so they survive restarts. Missed ones (laptop was off) are
announced when JARVIS next starts."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Literal

from jarvis.config import DATA_DIR
from jarvis.tools.registry import tool

log = logging.getLogger(__name__)
FILE = DATA_DIR / "reminders.json"
ALERT_SINK: Callable[[dict], None] | None = None   # set by main: spoken alert in voice mode
TASK_RUNNER: Callable[[dict], str] | None = None   # set by main: runs a background task through the agent
_lock = threading.Lock()
_started = False


def _load() -> list[dict[str, Any]]:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(items: list[dict[str, Any]]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps(items, indent=1), encoding="utf-8")


def _when_text(dt: datetime) -> str:
    now = datetime.now()
    day = ("today" if dt.date() == now.date() else "tomorrow" if dt.date() == (now + timedelta(days=1)).date()
           else dt.strftime("%A %d %b"))
    return f"{day} at {dt.strftime('%I:%M %p').lstrip('0')}"


def _add(due: datetime, message: str, kind: str, repeat: str = "none") -> dict[str, Any]:
    item = {"id": uuid.uuid4().hex[:6], "due": due.isoformat(timespec="seconds"), "message": message,
            "kind": kind, "repeat": repeat}
    with _lock:
        items = _load()
        items.append(item)
        _save(items)
    ensure_running()
    return item


def _run_task(item: dict[str, Any]) -> None:
    """A background job: the agent does it with its tools; report unless there's nothing new."""
    if not TASK_RUNNER:
        return
    try:
        result = (TASK_RUNNER(item) or "").strip()
    except Exception as e:
        log.exception("background task failed")
        result = f"I couldn't finish the task '{item['message']}': {e}"
    quiet = not result or "[nothing new]" in result.lower()
    log.info("task %s done (%s): %s", item["id"], "quiet" if quiet else "report", result[:200])
    with _lock:   # remember the latest result (short), so the next run can compare
        items = _load()
        for it in items:
            if it["id"] == item["id"]:
                it["last_result"] = result.replace("[nothing new]", "").strip()[:800] or it.get("last_result", "")
                it["last_run"] = datetime.now().isoformat(timespec="seconds")
        _save(items)
    if quiet:
        return
    alert = {"title": "Task update", "text": result, "speak": result}
    if ALERT_SINK:
        ALERT_SINK(alert)
    else:
        from jarvis.events import bus
        bus.emit("alert", title="Task update", text=result)


def _fire(item: dict[str, Any], late: bool) -> None:
    if item.get("kind") == "task":
        threading.Thread(target=_run_task, args=(item,), daemon=True, name="task").start()
        return
    msg = item["message"]
    if item["kind"] == "timer":
        speak = f"Your {msg} timer is done." if msg and msg != "timer" else "Time's up! Your timer just finished."
        title = "Timer done"
    else:
        speak = f"Hey, a reminder{' I missed while the laptop was off' if late else ''}: {msg}"
        title = "Reminder"
    alert = {"title": title, "text": msg, "speak": speak}
    log.info("reminder due: %s", msg)
    try:
        from jarvis.voice import sounds
        sounds.play(sounds.WAKE, wait=False)
    except Exception:
        pass
    if ALERT_SINK:
        ALERT_SINK(alert)
    else:
        from jarvis.events import bus
        bus.emit("alert", title=title, text=msg)


def _loop() -> None:
    time.sleep(8)   # let the voice finish starting, so a missed reminder is spoken rather than just shown
    while True:
        try:
            now = datetime.now()
            due: list[tuple[dict, bool]] = []
            with _lock:
                items, keep = _load(), []
                for it in items:
                    when = datetime.fromisoformat(it["due"])
                    if when <= now:
                        due.append((it, (now - when).total_seconds() > 300))
                        if it.get("every_minutes"):
                            while when <= now:
                                when += timedelta(minutes=float(it["every_minutes"]))
                            keep.append({**it, "due": when.isoformat(timespec="seconds")})
                        elif it.get("repeat") in ("daily", "weekly", "weekdays"):
                            step = timedelta(days=7 if it["repeat"] == "weekly" else 1)
                            while when <= now or (it["repeat"] == "weekdays" and when.weekday() >= 5):
                                when += step
                            keep.append({**it, "due": when.isoformat(timespec="seconds")})
                    else:
                        keep.append(it)
                if due:
                    _save(keep)
            for it, late in due:
                _fire(it, late)
        except Exception:
            log.exception("reminder loop")
        time.sleep(1)


def ensure_running() -> None:
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="reminders").start()


@tool()
def set_timer(minutes: float = 0, seconds: int = 0, label: str = "") -> str:
    """Start a countdown timer; JARVIS announces out loud when it's done ("set a 10 minute timer for the pasta").

    Args:
        minutes: Minutes.
        seconds: Extra seconds.
        label: What it's for, e.g. "pasta", "break".
    """
    total = minutes * 60 + seconds
    if total <= 0:
        return "How long should the timer be?"
    it = _add(datetime.now() + timedelta(seconds=total), label or "timer", "timer")
    m, s = divmod(int(total), 60)
    h, m = divmod(m, 60)
    span = " ".join(x for x in (f"{h} h" if h else "", f"{m} min" if m else "", f"{s} s" if s else "") if x)
    return f"Timer set for {span}{f' ({label})' if label else ''}, done at {_when_text(datetime.fromisoformat(it['due']))}."


@tool()
def set_reminder(when: str, message: str, repeat: Literal["none", "daily", "weekdays", "weekly"] = "none") -> str:
    """Set a reminder that JARVIS says out loud at that time (and sends to WhatsApp). Quick and needs no
    confirmation, so prefer this for "remind me to..." requests. Use schedule_meeting only if the user wants
    it on their Google Calendar. Get the date with get_datetime first if needed.

    Args:
        when: Local date and time, ISO format, e.g. "2026-11-30T18:00". Or minutes from now as "+45".
        message: What to remind them of, written as you'd say it, e.g. "start studying for Tuesday's exam".
        repeat: none, daily, weekdays or weekly.
    """
    try:
        due = (datetime.now() + timedelta(minutes=float(when[1:]))) if when.strip().startswith("+") \
            else datetime.fromisoformat(when.strip())
    except ValueError:
        return "I couldn't read that time; use a format like 2026-11-30T18:00."
    if due.tzinfo:
        due = due.astimezone().replace(tzinfo=None)
    if due <= datetime.now() and repeat == "none":
        return f"{_when_text(due)} has already passed. Pick a later time."
    _add(due, message, "reminder", repeat)
    rep = "" if repeat == "none" else f", repeating {repeat}"
    return f"Reminder set for {_when_text(due)}{rep}: {message}."


@tool()
def list_reminders() -> str:
    """The reminders and timers JARVIS is keeping, soonest first (with their ids)."""
    items = sorted(_load(), key=lambda i: i["due"])
    if not items:
        return "No reminders or timers set."
    out = []
    for it in items:
        due = datetime.fromisoformat(it["due"])
        left = ""
        if it["kind"] == "timer":
            secs = max(0, int((due - datetime.now()).total_seconds()))
            left = f" ({secs // 60} min {secs % 60} s left)"
        rep = f", {it['repeat']}" if it.get("repeat", "none") != "none" else ""
        if it.get("every_minutes"):
            rep = f", every {float(it['every_minutes']):g} min" + (" (reports changes only)" if it.get("notify") == "on_change" else "")
            if it.get("last_result"):
                rep += f"; last result: {it['last_result'][:120]}"
        out.append(f"[{it['id']}] {it['kind']}: {it['message']} - {_when_text(due)}{left}{rep}")
    return "\n".join(out)


@tool()
def cancel_reminder(match: str) -> str:
    """Cancel reminders/timers by id (from list_reminders), by words in the message, or "all".

    Args:
        match: An id, some words from it, or "all".
    """
    with _lock:
        items = _load()
        q = match.lower().strip()
        gone = [i for i in items if q == "all" or i["id"] == q or q in i["message"].lower()
                or (q in ("timer", "the timer") and i["kind"] == "timer")]
        _save([i for i in items if i not in gone])
    if not gone:
        return f"Nothing matched '{match}'."
    return "Cancelled: " + "; ".join(i["message"] for i in gone) + "."
