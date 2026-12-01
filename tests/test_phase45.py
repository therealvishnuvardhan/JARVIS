"""Phase 4 (HUD, event bus, hotkey) and Phase 5 (developer mode)."""

import asyncio
import socket
import time
from pathlib import Path

import pytest

from jarvis.brain.permissions import PermissionGate
from jarvis.dev import projects as P
from jarvis.dev import watcher as W
from jarvis.events import EventBus, bus
from jarvis.tools import dev
from jarvis.tools.registry import Tier, get_tool
from jarvis.voice import hotkey


# ------------------------------------------------------------ Phase 4

def test_event_bus_survives_a_broken_listener():
    b, got = EventBus(), []
    b.subscribe(lambda e: 1 / 0)
    b.subscribe(got.append)
    b.emit("state", value="listening")
    assert got[0]["type"] == "state" and got[0]["value"] == "listening"


def test_hotkey_parsing():
    flags, vk = hotkey.parse("ctrl+alt+j")
    assert vk == ord("J") and flags & 0x0002 and flags & 0x0001
    assert hotkey.parse("ctrl+shift+f9")[1] == 0x78
    with pytest.raises(ValueError):
        hotkey.parse("hyper+j")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_hud_server_replays_state_and_streams_events():
    import aiohttp
    from jarvis.hud.server import HudServer
    commands = []
    srv = HudServer(_free_port(), "hologram", on_command=commands.append, feeds_enabled=False)
    srv.start()
    bus.emit("state", value="thinking")
    bus.emit("tool", name="open_app", args={"name": "chrome"})

    async def client():
        async with aiohttp.ClientSession() as s:
            page = await s.get(srv.url)
            assert "J.A.R.V.I.S. HUD" in await page.text()
            async with s.ws_connect(srv.url + "ws") as ws:
                seen = [await ws.receive_json(timeout=5)]
                while not {"state", "tool"} <= {e["type"] for e in seen}:   # the replay, in any order
                    seen.append(await ws.receive_json(timeout=5))
                await ws.send_json({"cmd": "activate"})
                bus.emit("reply", text="Hi there")
                while True:
                    ev = await ws.receive_json(timeout=5)
                    if ev["type"] == "reply":
                        return seen, ev
    seen, live = asyncio.run(client())
    types = [e["type"] for e in seen]
    assert seen[0]["type"] == "hello" and seen[0]["theme"] == "hologram"
    assert "state" in types and "tool" in types
    assert live["text"] == "Hi there"
    time.sleep(0.2)
    assert commands == [{"cmd": "activate"}]


# ------------------------------------------------------------ Phase 5

@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "Projects"
    r.mkdir()
    monkeypatch.setattr(P, "PROJECTS_ROOT", r)
    monkeypatch.setattr(P, "open_editor", lambda folder, editor="": f"Opened {folder}")
    monkeypatch.setattr(P, "EDITS", P.EditLog())
    monkeypatch.setattr(P, "BACKUP_DIR", tmp_path / "backups")
    return r


def test_start_project_creates_plan_and_repo(root):
    out = dev.start_project("Face Attendance", "Attendance by face recognition.", "# Plan\n\n1. Do it", "Python")
    p = root / "face-attendance"
    assert (p / "PLAN.md").read_text().startswith("# Plan")
    assert "Attendance by face" in (p / "README.md").read_text()
    assert (p / "AGENTS.md").exists() and (p / ".gitignore").exists()
    assert "Opened" in out
    assert "already exists" in dev.start_project("face attendance", "x", "y")


def test_write_edit_and_undo(root):
    f = root / "app" / "main.py"
    assert get_tool("write_file").tier_for({"path": "app/main.py"}) is Tier.SAFE   # new file in projects
    dev.write_file("app/main.py", "x = 1\ny = 2\n")
    assert get_tool("write_file").tier_for({"path": "app/main.py"}) is Tier.CONFIRM  # overwriting asks
    assert "exactly once" in dev.edit_file("app/main.py", "z", "w")
    dev.edit_file("app/main.py", "y = 2", "y = 3")
    assert f.read_text() == "x = 1\ny = 3\n"
    dev.undo_edits()
    assert not f.exists()  # JARVIS created it, so undo removes it


def test_undo_restores_original(root):
    f = root / "keep.txt"
    f.write_text("original")
    dev.edit_file("keep.txt", "original", "changed")
    dev.write_file("keep.txt", "changed again")
    dev.undo_edits()
    assert f.read_text() == "original"


def test_dangerous_commands_are_blocked():
    t = get_tool("run_command")
    for cmd in ("format c:", "rd /s /q C:\\", "rm -rf /", "shutdown /s /t 0", "reg delete HKLM\\x", "diskpart"):
        assert t.tier_for({"command": cmd, "cwd": "."}) is Tier.BLOCKED, cmd
    assert t.tier_for({"command": "npm install", "cwd": "."}) is Tier.CONFIRM


def test_scoped_approval_asks_once_per_project(root):
    (root / "a").mkdir()
    (root / "a" / "f.txt").write_text("1")
    (root / "b").mkdir()
    (root / "b" / "f.txt").write_text("1")
    asked = []
    gate = PermissionGate(confirm=lambda q: asked.append(q) or True, ask_pin=lambda: "")
    edit = get_tool("edit_file")
    for _ in range(3):
        assert gate.check(edit, {"path": "a/f.txt", "old_text": "1", "new_text": "2"})[0]
    assert len(asked) == 1 and "edit files in a" in asked[0]
    gate.check(edit, {"path": "b/f.txt", "old_text": "1", "new_text": "2"})
    assert len(asked) == 2  # a different project asks again
    gate.forget_approvals()
    gate.check(edit, {"path": "a/f.txt", "old_text": "1", "new_text": "2"})
    assert len(asked) == 3  # a new conversation asks again


def test_python_check_finds_syntax_errors(root):
    proj = root / "py"
    proj.mkdir()
    (proj / "requirements.txt").write_text("")
    (proj / "ok.py").write_text("x = 1\n")
    assert P.check(proj).ok
    (proj / "bad.py").write_text("def f(:\n    pass\n")
    res = P.check(proj)
    assert not res.ok and res.errors


def test_watcher_alerts_on_new_errors(root):
    proj = root / "w"
    proj.mkdir()
    (proj / "requirements.txt").write_text("")
    (proj / "main.py").write_text("x = 1\n")
    alerts = []
    w = W.Watcher(proj, 0.3, alerts.append)
    assert w.start().ok
    time.sleep(0.5)
    (proj / "main.py").write_text("def broken(:\n")
    for _ in range(60):
        if alerts:
            break
        time.sleep(0.2)
    w.stop()
    assert alerts and "new error" in alerts[0]["title"] and "fix" in alerts[0]["speak"]
