"""Remote control from your phone over WhatsApp: chat with JARVIS in your own "Message yourself" chat.

JARVIS links to your WhatsApp as a linked device (like WhatsApp Web) through a small Node.js bridge
(jarvis/whatsapp_bridge). It only reads and writes that one self-chat; every other chat is ignored.
Link once:  python -m jarvis --whatsapp-link   (scan the QR with WhatsApp > Linked devices).
Permission prompts arrive as yes/no messages; PIN-protected actions are always refused remotely.

Note: this uses whatsapp-web.js, an unofficial client. Keep it to your own self-chat at a normal pace.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from jarvis.config import DATA_DIR, ROOT
from jarvis.events import bus

log = logging.getLogger(__name__)
BRIDGE = ROOT / "jarvis" / "whatsapp_bridge" / "bridge.mjs"
SESSION = DATA_DIR / "wa-baileys"
STATE_FILE = DATA_DIR / "whatsapp.json"
QR_FILE = DATA_DIR / "whatsapp-qr.png"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def linked() -> bool:
    """True once a phone has actually been paired (Baileys writes creds.json before that, without 'me')."""
    try:
        return bool(json.loads((SESSION / "creds.json").read_text(encoding="utf-8")).get("me"))
    except (OSError, ValueError):
        return False


class WhatsAppRemote:
    def __init__(self, on_message: Callable[[str], str], show_qr_in_console: bool = False) -> None:
        """on_message(text) runs a request through JARVIS and returns the reply text."""
        self.on_message, self.show_qr = on_message, show_qr_in_console
        self.proc: subprocess.Popen | None = None
        self.ready = threading.Event()
        self.me = ""
        self.busy = False
        self._answers: list[str] = []
        self._answer_ready = threading.Event()
        self._write_lock = threading.Lock()
        self._stopping = False
        try:
            self.chat = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("chat", "")
        except (OSError, ValueError):
            self.chat = ""

    # ------------------------------------------------------------ the Node bridge

    @staticmethod
    def kill_stale() -> int:
        """Stop bridges (and their headless browsers) left over from an earlier JARVIS run: they hold the
        WhatsApp session, and a new bridge can't start while they're alive."""
        import psutil
        session = str(SESSION).lower()
        killed = 0
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                cmd = " ".join(p.info["cmdline"] or []).lower()
                if (p.info["name"] or "").lower() == "node.exe" and "bridge." in cmd and "whatsapp_bridge" in cmd \
                        or (p.info["name"] or "").lower() == "msedge.exe" and "wa-session" in cmd:
                    if p.pid != os.getpid():
                        p.kill()
                        killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if killed:
            time.sleep(1.5)
        return killed

    def _spawn(self) -> None:
        from jarvis.hud.window import _edge
        if self.proc is None or self.proc.poll() is not None:
            self.kill_stale()
        node = shutil.which("node")
        if not node:
            raise RuntimeError("Node.js isn't installed, so WhatsApp can't connect.")
        env = {**os.environ, "JARVIS_BROWSER": _edge() or "", "JARVIS_WA_SESSION": str(SESSION),
               "JARVIS_WA_CHAT": self.chat, "PUPPETEER_SKIP_DOWNLOAD": "true"}
        if self.show_qr:
            env["JARVIS_WA_SHOW_QR"] = "1"
        SESSION.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen([node, str(BRIDGE)], cwd=str(BRIDGE.parent), env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=None if self.show_qr else subprocess.DEVNULL,
                                     text=True, encoding="utf-8", bufsize=1, creationflags=NO_WINDOW)

    def start(self) -> None:
        threading.Thread(target=self._supervise, daemon=True, name="whatsapp").start()

    def stop(self) -> None:
        self._stopping = True
        self._write({"type": "quit"})

    def _supervise(self) -> None:
        backoff = 5
        while not self._stopping:
            try:
                self._spawn()
                for line in self.proc.stdout:
                    self._event(line)
                self.proc.wait()
            except Exception as e:
                log.warning("whatsapp bridge: %s", e)
            was_up = self.ready.is_set()
            self.ready.clear()
            if self._stopping:
                return
            if was_up:          # it was working: a dropped connection just needs a quick reconnect
                backoff = 5
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)

    def _write(self, obj: dict) -> None:
        with self._write_lock:
            try:
                if self.proc and self.proc.stdin:
                    self.proc.stdin.write(json.dumps(obj) + "\n")
                    self.proc.stdin.flush()
            except OSError:
                pass

    def _event(self, line: str) -> None:
        try:
            ev = json.loads(line)
        except ValueError:
            return
        t = ev.get("type")
        if t == "qr":
            self._show_qr(ev["qr"])
        elif t == "ready":
            self.me = ev.get("me", "")
            first_time = not getattr(self, "_greeted", False) and getattr(self, "_qr_shown", False)
            self.ready.set()
            log.info("WhatsApp linked as %s", ev.get("name") or self.me)
            bus.emit("notice", text="WhatsApp connected")
            if first_time:  # just linked: say hello in the self-chat so the user knows where to talk
                self._greeted = True
                self.send("Hey! I'm connected. Message me here any time: ask me anything, or tell me to do "
                          "something on your laptop. I'll also ping you here if a deploy fails or a site goes down.")
        elif t == "chat_bound":
            self.chat = ev["chat"]
            STATE_FILE.write_text(json.dumps({"chat": self.chat}), encoding="utf-8")
        elif t == "message":
            self._handle(ev.get("text", ""))
        elif t in ("auth_failure", "disconnected", "error"):
            log.warning("whatsapp %s: %s", t, ev.get("message") or ev.get("reason"))
            if t == "disconnected" and "logged out" in str(ev.get("message") or ev.get("reason") or "").lower():
                bus.emit("notice", text="WhatsApp logged out; relink with --whatsapp-link")

    def _show_qr(self, data: str) -> None:
        import qrcode
        try:
            qrcode.make(data).save(QR_FILE)
        except OSError:  # the picture is open in a viewer that locks it: write a fresh copy next to it
            qrcode.make(data).save(QR_FILE.with_name(f"whatsapp-qr-{int(time.time())}.png"))
        bus.emit("notice", text="Scan the WhatsApp QR (WhatsApp > Linked devices)")
        if not getattr(self, "_qr_shown", False):   # open the picture once; it refreshes in place
            self._qr_shown = True
            try:
                os.startfile(QR_FILE)
            except OSError:
                pass

    # ------------------------------------------------------------ conversation

    def send(self, text: str) -> None:
        if self.ready.is_set() and text.strip():
            self._write({"type": "send", "text": text.strip()[:6000]})

    def _handle(self, text: str) -> None:
        if not text:
            return
        if self.busy:  # the answer to a yes/no question while a request is running
            self._answers.append(text)
            self._answer_ready.set()
            return
        threading.Thread(target=self._run, args=(text,), daemon=True).start()

    def _run(self, text: str) -> None:
        self.busy = True
        try:
            self.send(self.on_message(text) or "Done.")
        except Exception as e:
            log.exception("whatsapp request failed")
            self.send(f"Something went wrong: {e}")
        finally:
            self.busy = False

    def confirm(self, action: str) -> bool:
        """Ask in the chat and wait (up to 2 minutes) for yes/no."""
        self._answers.clear()
        self._answer_ready.clear()
        self.send(f"⚠️ {action}. Shall I go ahead? (yes / no)")
        if not self._answer_ready.wait(120):
            self.send("No answer, so I didn't do it.")
            return False
        from jarvis.voice.session import is_yes
        return is_yes(self._answers[-1])


def link(console) -> None:
    """One-time linking in the terminal: shows the QR, waits until WhatsApp is connected."""
    r = WhatsAppRemote(lambda t: "", show_qr_in_console=True)
    console.print("Open WhatsApp on your phone > [bold]Settings > Linked devices > Link a device[/], and scan the "
                  f"QR below (also saved as {QR_FILE}).")
    r.start()
    if r.ready.wait(300):
        console.print(f"[green]WhatsApp linked.[/] Open your [bold]'Message yourself'[/] chat and say hi to JARVIS.")
        time.sleep(2)
    else:
        console.print("[yellow]Didn't link within 5 minutes. Run it again when you're ready.[/]")
    r.stop()
    time.sleep(2)
