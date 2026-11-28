"""Starts the HUD and decides when its window shows: up on wake, hidden when JARVIS goes back to sleep,
when you say goodbye, or when it opens an app for you (so the HUD doesn't cover what you asked for)."""

from __future__ import annotations

import logging
import threading
from typing import Callable

from jarvis.config import Config
from jarvis.events import bus
from jarvis.hud.server import HudServer
from jarvis.hud.window import HudWindow

log = logging.getLogger(__name__)
# Tools that put another window in front: the HUD steps aside when they succeed.
OPENS_SOMETHING = {"open_app", "open_url", "open_path", "open_in_editor", "start_project", "whatsapp_message",
                   "whatsapp_call", "open_vercel"}


class HudController:
    def __init__(self, cfg: Config, on_activate: Callable[[], None] | None = None, background: bool = False,
                 user: str = "", voice: bool = True) -> None:
        h = cfg.hud
        self.hide_when_idle = bool(h["hide_when_idle"])
        self.background = background
        self.server = HudServer(int(h["port"]), h["theme"], on_command=self._command,
                                config={"name": cfg.assistant_name, "user": user or cfg.user_name, "voice": voice},
                                weather_city=str(h.get("weather_city") or ""))
        url = self.server.url + ("?wait" if background else "")
        self.window = HudWindow(url, fullscreen=bool(h["fullscreen"]))
        self._on_activate = on_activate or (lambda: None)
        self._hide_timer: threading.Timer | None = None

    def start(self) -> None:
        self.server.start()
        bus.subscribe(self._on_event)
        if self.background:
            self.window.open_hidden()   # loads now so the first wake is instant, but stays out of sight
        else:
            self.window.open()
        log.info("HUD at %s", self.server.url)

    def _command(self, msg: dict) -> None:
        if msg.get("cmd") == "activate":
            self._on_activate()
        elif msg.get("cmd") == "theme" and msg.get("value") in ("reactor", "hologram"):
            self.server.theme = msg["value"]

    def _cancel_hide(self) -> None:
        if self._hide_timer:
            self._hide_timer.cancel()
            self._hide_timer = None

    def _hide_after(self, seconds: float) -> None:
        self._cancel_hide()
        self._hide_timer = threading.Timer(seconds, self.window.hide)
        self._hide_timer.daemon = True
        self._hide_timer.start()

    def _on_event(self, ev: dict) -> None:
        t = ev["type"]
        if t in ("wake", "alert"):
            self._cancel_hide()
            self.window.show()
        elif t == "sleep" and self.hide_when_idle:
            self._hide_after(1.2)   # let the last words finish on screen
        elif t == "tool_end" and ev.get("ok") and ev.get("name") in OPENS_SOMETHING:
            self._cancel_hide()
            self.window.hide()
