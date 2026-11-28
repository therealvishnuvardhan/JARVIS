"""Logging: a debug log file plus an append-only audit log of every action JARVIS takes."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from jarvis.config import DATA_DIR

LOG_DIR = DATA_DIR / "logs"


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=LOG_DIR / "jarvis.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        encoding="utf-8",
    )


def audit(event: str, **fields: Any) -> None:
    """Append one JSON line to data/logs/actions.jsonl."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event, **fields}
    with open(LOG_DIR / "actions.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
