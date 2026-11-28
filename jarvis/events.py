"""A tiny publish/subscribe bus. The core emits what it's doing; the HUD (and later the sentinel) listen.

    bus.emit("state", value="listening")
    bus.subscribe(lambda event: print(event))      # event = {"type": "state", "value": "listening", "ts": ...}

Emitting never blocks or raises: a broken listener must not break JARVIS.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

log = logging.getLogger(__name__)
Listener = Callable[[dict[str, Any]], None]


class EventBus:
    def __init__(self) -> None:
        self._listeners: list[Listener] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Listener) -> None:
        with self._lock:
            self._listeners.append(fn)

    def unsubscribe(self, fn: Listener) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def emit(self, type_: str, **data: Any) -> None:
        event = {"type": type_, "ts": time.time(), **data}
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:
                log.exception("event listener failed for %s", type_)


bus = EventBus()
