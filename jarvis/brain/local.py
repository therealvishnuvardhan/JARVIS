"""The local brain: a small open-source model running on this laptop through Ollama. Free and private,
but less capable than Claude, so it gets the everyday tools only (apps, volume, files, time, email/calendar
reading...). Say "switch to local mode" / "switch back to Claude" to change brains.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace
from typing import Any

from jarvis.brain.costs import RequestStats
from jarvis.brain.persona import _base_prompt

log = logging.getLogger(__name__)

# Tools a small model handles well. Anything heavier (coding, deploys, sending) needs Claude.
LOCAL_TOOLS = {
    "get_datetime", "system_status", "set_volume", "change_volume", "mute", "set_brightness", "lock_pc",
    "open_app", "close_app", "list_open_windows", "open_url", "find_files", "list_folder", "open_path",
    "list_emails", "list_events", "find_contact", "check_site", "devops_status", "list_projects", "open_in_editor",
    "play_youtube", "open_in_chrome", "media_control", "set_timer", "set_reminder", "list_reminders",
    "cancel_reminder", "get_weather", "window_control", "show_desktop", "open_settings", "delete_files",
    "move_files", "copy_files", "rename_file", "create_folder", "take_screenshot", "get_clipboard",
}
LOCAL_NOTE = """

You are running on a small LOCAL model on the laptop (private, free, offline-capable), so keep replies short and
simple. You only have everyday tools here. If {name} asks for something big (coding, planning a project, writing a
long email, sending messages, deployments), say it's a job for the cloud brain and suggest "switch back to Claude"."""


class LocalUnavailable(Exception):
    pass


class LocalBrain:
    def __init__(self, cfg, url: str, model: str) -> None:
        self.cfg, self.url, self.model = cfg, url.rstrip("/"), model
        self.messages: list[dict[str, Any]] = []
        self.rebuild()

    def rebuild(self) -> None:
        # "/no_think": Qwen3's switch for answering straight away (otherwise it reasons at length first).
        self.system = _base_prompt(self.cfg) + LOCAL_NOTE.format(name=self.cfg.user_name or "the user") + "\n/no_think"

    # ------------------------------------------------------------ server checks

    def _post(self, path: str, body: dict, timeout: float = 600):
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        return urllib.request.urlopen(req, timeout=timeout)

    def _tags(self) -> list[str]:
        with urllib.request.urlopen(self.url + "/api/tags", timeout=3) as r:
            return [m["name"] for m in json.loads(r.read()).get("models", [])]

    def _start_server(self) -> bool:
        """Start 'ollama serve' in the background (hidden) if Ollama is installed but not running."""
        import os
        import shutil
        import subprocess
        import time
        exe = shutil.which("ollama") or os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe")
        if not os.path.exists(exe):
            return False
        env = dict(os.environ)
        if os.path.isdir(r"D:\Ollama\models"):   # models live on D: (keep C: free); Ollama can't follow junctions
            env["OLLAMA_MODELS"] = r"D:\Ollama\models"
        subprocess.Popen([exe, "serve"], creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        for _ in range(20):
            time.sleep(0.5)
            try:
                self._tags()
                return True
            except (urllib.error.URLError, OSError):
                pass
        return False

    def check(self) -> None:
        """Raise LocalUnavailable with a friendly reason if Ollama or the model isn't ready."""
        try:
            names = self._tags()
        except (urllib.error.URLError, OSError):
            if not self._start_server():
                raise LocalUnavailable("I couldn't start my local brain. Is Ollama installed?")
            names = self._tags()
        if self.model not in names and f"{self.model}:latest" not in names:
            if self._pulling:
                raise LocalUnavailable(f"Still downloading my local brain ({self._pulling}). I'll stay on Claude "
                                       "and tell you the moment it's ready.")
            threading.Thread(target=self._pull, daemon=True, name="ollama-pull").start()
            raise LocalUnavailable("My local brain isn't downloaded yet, so I'm grabbing it now. It's about "
                                   "two and a half gigs, saved on the D drive. I'll stay on Claude meanwhile and "
                                   "tell you when it's ready.")

    _pulling = ""   # progress text while a download is running

    def _pull(self) -> None:
        """Download the model through Ollama (it saves to Ollama's model folder, which is on D:)."""
        log.info("pulling local model %s", self.model)
        self._pulling = "starting"
        ok = False
        try:
            with self._post("/api/pull", {"model": self.model, "stream": True}, timeout=3600) as r:
                for line in r:
                    try:
                        st = json.loads(line)
                    except ValueError:
                        continue
                    if st.get("error"):
                        raise RuntimeError(st["error"])
                    if st.get("total"):
                        self._pulling = f"{100 * st.get('completed', 0) / st['total']:.0f}% done"
                    if st.get("status") == "success":
                        ok = True
        except Exception as e:
            log.warning("local model download failed: %s", e)
        finally:
            self._pulling = ""
        speak = ("My local brain finished downloading. Say 'switch to local mode' whenever you like." if ok else
                 "Sorry, downloading my local brain failed. Check the internet and ask me again.")
        log.info("local model download %s", "finished" if ok else "failed")
        from jarvis.tools import reminders   # reuse the spoken-alert path
        if reminders.ALERT_SINK:
            reminders.ALERT_SINK({"title": "Local brain", "text": self.model, "speak": speak})

    def warm_up(self) -> None:
        """Load the model into memory so the first local answer is quick."""
        try:
            self._post("/api/generate", {"model": self.model, "prompt": "", "keep_alive": "30m"}, timeout=120).read()
        except Exception as e:
            log.info("local warm-up failed: %s", e)

    def reset(self) -> None:
        self.messages.clear()

    # ------------------------------------------------------------ the loop

    def ask(self, agent, text: str, stats: RequestStats) -> str:
        tools = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                   "parameters": t.input_schema}}
                 for t in agent.tools if t.name in LOCAL_TOOLS]
        self.messages.append({"role": "user", "content": text + " /no_think"})
        self.messages = self.messages[-24:]
        reply: list[str] = []
        for _ in range(6):
            if getattr(agent, "cancelled", False):
                break
            content, calls, usage = self._turn(tools, agent.callbacks.on_text)
            reply.append(content)
            if f"local:{self.model}" not in stats.models:
                stats.models.append(f"local:{self.model}")
            stats.calls += 1
            stats.input_tokens += usage.get("prompt_eval_count", 0)
            stats.output_tokens += usage.get("eval_count", 0)
            msg: dict[str, Any] = {"role": "assistant", "content": content}
            if calls:
                msg["tool_calls"] = calls
            self.messages.append(msg)
            if not calls:
                break
            for call in calls:
                fn = call.get("function", {})
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                block = SimpleNamespace(id=uuid.uuid4().hex, name=fn.get("name", ""), input=args)
                result = agent._run_tool(block)
                self.messages.append({"role": "tool", "tool_name": block.name, "content": str(result.get("content", ""))})
            reply.append("\n")
        return "".join(reply).strip()

    def _turn(self, tools: list[dict], on_text) -> tuple[str, list[dict], dict]:
        body = {"model": self.model, "stream": True, "think": False, "keep_alive": "30m",
                "messages": [{"role": "system", "content": self.system}] + self.messages,
                "tools": tools, "options": {"num_ctx": 8192, "temperature": 0.7}}
        content, calls, usage = [], [], {}
        try:
            with self._post("/api/chat", body) as r:
                for line in r:
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if chunk.get("error"):
                        raise LocalUnavailable(f"Local model error: {chunk['error']}")
                    m = chunk.get("message") or {}
                    content.append(m.get("content") or "")
                    calls += m.get("tool_calls") or []
                    if chunk.get("done"):
                        usage = chunk
        except urllib.error.HTTPError as e:
            raise LocalUnavailable(f"Local model error: {e.read().decode(errors='replace')[:200]}") from e
        except (urllib.error.URLError, ConnectionError) as e:
            raise LocalUnavailable("Lost the connection to the local brain (Ollama).") from e
        # Small "thinking" models may reason out loud before answering (sometimes without an opening <think>
        # tag). Local replies are short, so collect the whole reply and keep only the answer.
        text = "".join(content)
        text = text.split("</think>")[-1].replace("<think>", "").strip()
        if text:
            on_text(text)
        return text, calls, usage
