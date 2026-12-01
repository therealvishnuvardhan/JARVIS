"""A local full-text index of the user's documents (PDF, Word, PowerPoint, text, Markdown) in their main folders,
so JARVIS can search and cite them. SQLite FTS5 in data/docindex.db; updated in the background, only re-reading
files that changed."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

from jarvis.config import DATA_DIR

log = logging.getLogger(__name__)
DB = DATA_DIR / "docindex.db"
EXTS = {".pdf", ".docx", ".pptx", ".txt", ".md"}
SKIP = {"node_modules", ".git", ".venv", "venv", "__pycache__", "appdata", "$recycle.bin", "site-packages", ".cache"}
MAX_BYTES = 40_000_000
_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10, check_same_thread=False)
    c.execute("create table if not exists files(path text primary key, mtime real, size integer)")
    c.execute("create virtual table if not exists docs using fts5(path unindexed, title, body, tokenize='porter unicode61')")
    return c


def roots() -> list[Path]:
    from jarvis.tools import files
    out = []
    for r in files.SEARCH_ROOTS or ["~/Desktop", "~/Documents", "~/Downloads"]:
        p = Path(os.path.expanduser(r))
        if p.is_dir() and p.parent != p:   # skip whole drives (too big); user folders only
            out.append(p)
    return out


def extract(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            r = PdfReader(str(path))
            return "\n".join((pg.extract_text() or "") for pg in r.pages[:80])
        if ext == ".docx":
            import docx
            d = docx.Document(str(path))
            return "\n".join(p.text for p in d.paragraphs)
        if ext == ".pptx":
            import zipfile
            with zipfile.ZipFile(path) as z:
                xml = " ".join(z.read(n).decode("utf8", "ignore") for n in z.namelist()
                               if n.startswith("ppt/slides/slide") and n.endswith(".xml"))
            return " ".join(re.findall(r"<a:t>([^<]*)</a:t>", xml))
        return path.read_text(encoding="utf-8", errors="ignore")[:2_000_000]
    except Exception as e:
        log.debug("can't read %s: %s", path, e)
        return ""


def update(budget_seconds: float = 120) -> tuple[int, int]:
    """Index new/changed files (and drop deleted ones), for at most budget_seconds. Returns (indexed, total)."""
    if not _lock.acquire(blocking=False):
        return 0, -1   # another update is running
    try:
        c = _conn()
        known = {p: (m, s) for p, m, s in c.execute("select path, mtime, size from files")}
        seen, done, deadline = set(), 0, time.monotonic() + budget_seconds
        for root in roots():
            for dirpath, dirs, names in os.walk(root):
                dirs[:] = [d for d in dirs if d.lower() not in SKIP and not d.startswith(".")]
                for n in names:
                    p = Path(dirpath) / n
                    if p.suffix.lower() not in EXTS:
                        continue
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    key = str(p)
                    seen.add(key)
                    if st.st_size > MAX_BYTES or known.get(key) == (st.st_mtime, st.st_size):
                        continue
                    if time.monotonic() > deadline:
                        continue
                    text = extract(p)
                    c.execute("delete from docs where path = ?", (key,))
                    c.execute("insert into docs(path, title, body) values (?, ?, ?)", (key, p.stem, text))
                    c.execute("insert or replace into files values (?, ?, ?)", (key, st.st_mtime, st.st_size))
                    done += 1
                    if done % 25 == 0:
                        c.commit()
        if time.monotonic() <= deadline:   # full walk finished: forget files that no longer exist
            for gone in set(known) - seen:
                c.execute("delete from docs where path = ?", (gone,))
                c.execute("delete from files where path = ?", (gone,))
        c.commit()
        total = c.execute("select count(*) from files").fetchone()[0]
        c.close()
        if done:
            log.info("document index: %d new/changed, %d total", done, total)
        return done, total
    finally:
        _lock.release()


def search(query: str, limit: int = 8) -> list[dict]:
    words = [w for w in re.findall(r"[\w']+", query.lower()) if len(w) > 2]
    if not words:
        return []
    q = " OR ".join(f'"{w}"' for w in words[:12])
    c = _conn()
    try:
        rows = c.execute("select path, title, snippet(docs, 2, '«', '»', ' … ', 28), bm25(docs, 0, 4.0, 1.0) as s "
                         "from docs where docs match ? order by s limit ?", (q, limit)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    c.close()
    return [{"path": p, "title": t, "snippet": re.sub(r"\s+", " ", s)} for p, t, s, _ in rows]


_started = False


def start_background() -> None:
    """Keep the index fresh: first pass a minute after start-up, then every 6 hours."""
    global _started
    if _started:
        return
    _started = True

    def loop() -> None:
        time.sleep(60)
        while True:
            try:
                update(600)
            except Exception:
                log.exception("document index")
            time.sleep(6 * 3600)
    threading.Thread(target=loop, daemon=True, name="docindex").start()
