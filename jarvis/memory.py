"""Long-term memory (Phase 8): facts JARVIS learns about you, and a short log of past conversations.

Stored locally in data/memory.db (SQLite). Never uploaded except as context in your own requests.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime

from jarvis.config import DATA_DIR

DB = DATA_DIR / "memory.db"
_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS facts (id INTEGER PRIMARY KEY, text TEXT NOT NULL, kind TEXT, created TEXT, used TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS episodes (id INTEGER PRIMARY KEY, at TEXT, said TEXT, reply TEXT)")
    return con


def remember(text: str, kind: str = "fact") -> int:
    text = text.strip()
    with _lock, _db() as con:
        dup = con.execute("SELECT id FROM facts WHERE lower(text) = lower(?)", (text,)).fetchone()
        if dup:
            return dup[0]
        now = datetime.now().isoformat(timespec="seconds")
        return con.execute("INSERT INTO facts (text, kind, created, used) VALUES (?, ?, ?, ?)", (text, kind, now, now)).lastrowid


def _words(q: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", q.lower()) if len(w) > 2][:8]


def recall(query: str = "", limit: int = 15) -> list[tuple[int, str, str]]:
    """Facts matching any word of the query (most recently used first); everything recent if no query."""
    with _lock, _db() as con:
        words = _words(query)
        if words:
            where = " OR ".join("lower(text) LIKE ?" for _ in words)
            rows = con.execute(f"SELECT id, text, created FROM facts WHERE {where} ORDER BY used DESC LIMIT ?",
                               [f"%{w}%" for w in words] + [limit]).fetchall()
            if rows:
                now = datetime.now().isoformat(timespec="seconds")
                con.executemany("UPDATE facts SET used = ? WHERE id = ?", [(now, r[0]) for r in rows])
            return rows
        return con.execute("SELECT id, text, created FROM facts ORDER BY used DESC LIMIT ?", (limit,)).fetchall()


def forget(query: str) -> int:
    with _lock, _db() as con:
        if query.strip().isdigit():
            return con.execute("DELETE FROM facts WHERE id = ?", (int(query),)).rowcount
        return con.execute("DELETE FROM facts WHERE lower(text) LIKE ?", (f"%{query.lower().strip()}%",)).rowcount


def log_turn(said: str, reply: str) -> None:
    if not said.strip():
        return
    with _lock, _db() as con:
        con.execute("INSERT INTO episodes (at, said, reply) VALUES (?, ?, ?)",
                    (datetime.now().isoformat(timespec="minutes"), said.strip()[:400], reply.strip()[:400]))


def past_conversations(query: str = "", days: int = 30, limit: int = 12) -> list[tuple[str, str, str]]:
    with _lock, _db() as con:
        since = datetime.now().fromordinal(datetime.now().toordinal() - days).isoformat()
        words = _words(query)
        if words:
            where = " OR ".join("(lower(said) LIKE ? OR lower(reply) LIKE ?)" for _ in words)
            args: list = sum(([f"%{w}%", f"%{w}%"] for w in words), [])
            return con.execute(f"SELECT at, said, reply FROM episodes WHERE at >= ? AND ({where}) ORDER BY at DESC LIMIT ?",
                               [since] + args + [limit]).fetchall()
        return con.execute("SELECT at, said, reply FROM episodes WHERE at >= ? ORDER BY at DESC LIMIT ?",
                           (since, limit)).fetchall()


def context_note(limit: int = 12) -> str:
    """A short 'what you know about the user' note to start each conversation with."""
    facts = recall("", limit)
    if not facts:
        return ""
    return "[Things you remember about the user: " + "; ".join(f[1] for f in facts) + "]"
