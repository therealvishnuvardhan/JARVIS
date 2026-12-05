"""Starts the HUD and decides when its window shows: up on wake, hidden when JARVIS goes back to sleep,
when you say goodbye, or when it opens an app for you (so the HUD doesn't cover what you asked for)."""

from __future__ import annotations

import logging
import threading
from typing import Callable

from jarvis.config import Config
from jarvis.events import bus
from jarvis.hud.server import HudServer
from jarvis.hud.window import HudWindow, user_busy

log = logging.getLogger(__name__)
# Tools that put another window in front: the HUD steps aside when they succeed.
OPENS_SOMETHING = {"open_app", "open_url", "open_path", "open_in_editor", "start_project", "whatsapp_message",
                   "whatsapp_call", "open_vercel", "open_in_chrome", "play_youtube",
                   "google_search", "play_spotify", "open_settings"}


class HudController:
    def __init__(self, cfg: Config, on_activate: Callable[[], None] | None = None, background: bool = False,
                 user: str = "", voice: bool = True) -> None:
        h = cfg.hud
        self.hide_when_idle = bool(h["hide_when_idle"])
        self.cfg = cfg
        self.workspace_open = False
        self.board_open = False
        self.stark_on = False
        self.ghost_on = False
        self.background = background
        self.server = HudServer(int(h["port"]), h["theme"], on_command=self._command,
                                config={"name": cfg.assistant_name, "user": user or cfg.user_name, "voice": voice},
                                weather_city=str(h.get("weather_city") or ""))
        url = self.server.url + ("?wait" if background else "")
        self.window = HudWindow(url, fullscreen=bool(h["fullscreen"]))
        self._on_activate = on_activate or (lambda: None)
        self.on_chat: Callable[[str], None] = lambda text: None   # typed messages from the HUD workspace
        self._hide_timer: threading.Timer | None = None

    def start(self) -> None:
        self.server.start()
        bus.subscribe(self._on_event)
        from jarvis.tools.settings import load_layout
        bus.emit("layout", **load_layout())
        self.window.close_stale()       # a HUD left over from the last run would show the old page
        if self.background:
            self.window.open_hidden()   # loads now so the first wake is instant, but stays out of sight
        else:
            self.window.open()
        log.info("HUD at %s", self.server.url)

    @property
    def focus_mode(self) -> bool:
        return bool(self.cfg.hud.get("focus_mode", True))

    def _command(self, msg: dict) -> None:
        if msg.get("cmd") == "activate":
            self._on_activate()
        elif msg.get("cmd") == "workspace":
            self.workspace_open = bool(msg.get("open"))
        elif msg.get("cmd") == "board":
            self.board_open = bool(msg.get("open"))
            if not self.board_open:
                from jarvis.tools import board
                board.BOARD["open"] = False
        elif msg.get("cmd") == "stark":   # from the HUD: Esc / mode buttons
            from jarvis import stark
            if msg.get("on") is False:
                threading.Thread(target=stark.ENGINE.stop, daemon=True).start()
            elif msg.get("mode") in stark.MODES:
                stark.ENGINE.set_mode(msg["mode"])
        elif msg.get("cmd") == "confirm_answer" and msg.get("value") in ("yes", "no"):   # YES / NO tapped
            bus.emit("confirm_answer", value=msg["value"])
        elif msg.get("cmd") == "call_end":   # the HUD's hang-up button during an AI call
            from jarvis import phonecall
            phonecall.ABORT.set()
        elif msg.get("cmd") == "contact_pick" and msg.get("name"):   # tapped a contact card on the HUD
            bus.emit("contact_pick", name=str(msg["name"])[:80])
        elif msg.get("cmd") == "stark_drawing" and msg.get("svg"):   # 👍 in draw mode
            from jarvis.tools import board
            res = board.whiteboard_draw(str(msg["svg"]), caption="Drawn in the air")
            bus.emit("notice", text="Your drawing is on the whiteboard" if "diagram" in res else res)
        elif msg.get("cmd") == "stark_snapshot" and str(msg.get("png", "")).startswith("data:image/png;base64,"):
            import base64
            from datetime import datetime
            from pathlib import Path
            folder = Path.home() / "Pictures" / "JARVIS"
            folder.mkdir(parents=True, exist_ok=True)
            out = folder / f"stark-{datetime.now():%Y%m%d-%H%M%S}.png"
            out.write_bytes(base64.b64decode(msg["png"].split(",", 1)[1]))
            bus.emit("notice", text=f"Snapshot saved: {out.name}")
        elif msg.get("cmd") == "ghost" and msg.get("disengage"):   # the HUD's "stand down" button
            from jarvis import ghost
            from jarvis.brain.permissions import pin_is_set
            if not pin_is_set():   # with a PIN set, disengaging needs the owner's voice instead
                threading.Thread(target=ghost.PROTOCOL.disengage, daemon=True).start()
            else:
                bus.emit("notice", text="Say 'Jarvis, disengage Ghost Protocol' to stand down")
        elif msg.get("cmd") == "stark_stl" and msg.get("stl"):          # 👍 in hologram mode
            from jarvis import stark
            threading.Thread(target=stark.save_stl, args=(str(msg.get("name") or "hologram"), str(msg["stl"])),
                             daemon=True).start()
        elif msg.get("cmd") == "board_save":
            from jarvis.tools import board
            threading.Thread(target=board.whiteboard_save, args=(str(msg.get("format") or "pdf"),),
                             daemon=True).start()
        elif msg.get("cmd") == "chat" and str(msg.get("text", "")).strip():
            self.on_chat(str(msg["text"]).strip())
        elif msg.get("cmd") == "open_file" and msg.get("path"):
            import os
            from pathlib import Path
            p = Path(str(msg["path"]))
            if p.exists() and p.suffix.lower() in (".pdf", ".docx", ".md", ".txt", ".html"):
                os.startfile(p)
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
        if t == "hud_window":   # "close the HUD" / "show your display"
            self._cancel_hide()
            if ev.get("action") == "hide":
                self.board_open = self.workspace_open = False
                self.window.hide()
            else:
                self.window.show()
            return
        if t == "call_status" and ev.get("active") and ev.get("state") == "ringing":   # show the call bar
            self._cancel_hide()
            if not (self.focus_mode and user_busy()):
                self.window.show()
            return
        if t == "contacts":   # the contact picker needs to be seen (unless the user is in a game/meeting)
            self._cancel_hide()
            if not (self.focus_mode and user_busy()):
                self.window.show()
            return
        if t == "ghost":   # lockdown: the red HUD stays on screen until it's disengaged
            self.ghost_on = bool(ev.get("active"))
            self._cancel_hide()
            if self.ghost_on:
                self.window.show()
            return
        if t == "stark_state":   # Stark mode: HUD on screen, except in air-mouse mode (you need your desktop)
            self.stark_on = bool(ev.get("on"))
            self._cancel_hide()
            if self.stark_on and ev.get("mode") != "mouse":
                self.window.show()
            elif self.stark_on:
                self.window.hide()
            return
        if t == "board":
            self.board_open = bool(ev.get("open"))
            if ev.get("op") != "open":
                return
            t = "workspace_open"   # show the HUD, even over an app the user asked JARVIS to open
        if t in ("wake", "alert", "document", "workspace_open"):
            self._cancel_hide()
            busy = user_busy() if self.focus_mode and t != "workspace_open" else None
            if busy:
                log.info("focus mode (%s): voice only, HUD stays hidden", busy)
                bus.emit("notice", text=f"Focus mode ({busy}): voice only")
            else:
                self.window.show()
        elif t == "shutdown":
            self._hide_after(1.6)   # after the power-down animation
        elif t == "sleep" and self.hide_when_idle and not self.workspace_open and not self.board_open \
                and not self.stark_on and not self.ghost_on:
            self._hide_after(1.2)   # let the last words finish on screen
        elif t == "tool_end" and ev.get("ok") and ev.get("name") in OPENS_SOMETHING and not self.board_open \
                and not self.stark_on and not self.ghost_on and self.cfg.hud.get("step_aside", True):
            self._cancel_hide()
            self.window.hide()
