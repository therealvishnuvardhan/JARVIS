"""The local error watcher: while you code, JARVIS re-checks the project whenever you save a file.

When new errors appear it raises an alert (spoken in voice mode: "Sir, two new errors in my-app…
shall I fix them?"); when they're gone it says so on the HUD. It polls file modification times, so it
needs no extra packages and ignores node_modules, .git, build output and virtual environments.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

from jarvis.dev import projects
from jarvis.events import bus

log = logging.getLogger(__name__)
AlertSink = Callable[[dict], None]


def _snapshot(root: Path) -> dict[str, float]:
    snap: dict[str, float] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in projects.SKIP_DIRS and not d.startswith(".")]
        for f in filenames:
            if Path(f).suffix in projects.CODE_EXT:
                p = os.path.join(dirpath, f)
                try:
                    snap[p] = os.stat(p).st_mtime
                except OSError:
                    pass
        if len(snap) > 5000:  # not a source tree we should be polling
            break
    return snap


class Watcher:
    def __init__(self, root: Path, interval: float, alert: AlertSink) -> None:
        self.root, self.interval, self.alert = root, interval, alert
        self._stop = threading.Event()
        self.known_errors: set[str] = set()
        self.last_result: projects.CheckResult | None = None
        self.thread = threading.Thread(target=self._loop, daemon=True, name=f"watch-{root.name}")

    def start(self) -> projects.CheckResult:
        """Run a first check (the baseline), then watch in the background."""
        self._snap = _snapshot(self.root)  # taken now, so saves made during the first check still count
        res = projects.check(self.root)
        self.last_result = res
        self.known_errors = set(res.errors)
        self.thread.start()
        return res

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        snap = self._snap
        while not self._stop.wait(self.interval):
            new = _snapshot(self.root)
            if new == snap:
                continue
            changed = [Path(p).name for p, m in new.items() if snap.get(p) != m][:3]
            snap = new
            time.sleep(1.5)  # let editors finish writing (format-on-save etc.)
            if self._stop.is_set():
                return
            snap = _snapshot(self.root)
            res = projects.check(self.root)
            self.last_result = res
            errors = set(res.errors)
            fresh = errors - self.known_errors
            log.info("watch %s: %d errors (%d new) after %s changed", self.root.name, len(errors), len(fresh), changed)
            if fresh:
                n = len(fresh)
                first = sorted(fresh)[0][:200]
                self.alert({
                    "title": f"{n} new error{'s' if n > 1 else ''} in {self.root.name}",
                    "text": "\n".join(sorted(fresh)[:8]),
                    "speak": (f"Sorry to interrupt. I spotted {n} new error{'s' if n > 1 else ''} in "
                              f"{self.root.name} after you saved {', '.join(changed) or 'a file'}. "
                              f"Shall I fix {'them' if n > 1 else 'it'}?"),
                    "project": str(self.root),
                    "first": first,
                })
            elif self.known_errors and not errors:
                bus.emit("notice", text=f"{self.root.name}: all errors fixed ✓")
            self.known_errors = errors


WATCHERS: dict[str, Watcher] = {}
ALERT_SINK: AlertSink = lambda a: bus.emit("alert", title=a["title"], text=a["text"])  # main.py replaces this


def watch(root: Path, interval: float) -> Watcher:
    key = str(root).lower()
    if key in WATCHERS:
        return WATCHERS[key]
    w = Watcher(root, interval, lambda a: ALERT_SINK(a))
    WATCHERS[key] = w
    return w


def unwatch(root: Path | None = None) -> list[str]:
    keys = [str(root).lower()] if root else list(WATCHERS)
    stopped = []
    for k in keys:
        w = WATCHERS.pop(k, None)
        if w:
            w.stop()
            stopped.append(w.root.name)
    return stopped
