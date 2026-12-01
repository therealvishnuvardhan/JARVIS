"""Self-upgrade safety: secrets are off limits, failed updates roll back, passing updates restart JARVIS."""

from types import SimpleNamespace

from jarvis.config import ROOT
from jarvis.dev import projects as P
from jarvis.tools import selfdev
from jarvis.tools.registry import Tier, get_tool


def test_secrets_are_protected():
    assert selfdev.is_protected(ROOT / ".env")
    assert selfdev.is_protected(ROOT / "data" / "google" / "token.json")
    assert not selfdev.is_protected(ROOT / "jarvis" / "main.py")
    assert get_tool("edit_file").tier_for({"path": str(ROOT / ".env"), "old_text": "a", "new_text": "b"}) is Tier.BLOCKED
    assert get_tool("write_file").tier_for({"path": str(ROOT / "data" / "x.txt"), "content": ""}) is Tier.BLOCKED
    from jarvis.tools import dev
    assert "private" in dev.read_file(str(ROOT / ".env"))


def test_failed_update_rolls_back(tmp_path, monkeypatch):
    f = tmp_path / "mod.py"
    f.write_text("x = 1\n")
    log = P.EditLog()
    monkeypatch.setattr(P, "EDITS", log)
    monkeypatch.setattr(selfdev, "ROOT", tmp_path)
    log.before_change(f)
    f.write_text("x = broken(\n")
    restarted = []
    monkeypatch.setattr(selfdev, "RESTART", lambda: restarted.append(1))
    monkeypatch.setattr(selfdev.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="1 failed", stderr=""))
    out = selfdev.apply_self_update("try something")
    assert "rolled back" in out and f.read_text() == "x = 1\n" and not restarted


def test_passing_update_restarts(monkeypatch):
    restarted = []
    monkeypatch.setattr(selfdev, "RESTART", lambda: restarted.append(1))
    monkeypatch.setattr(selfdev.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="80 passed", stderr=""))
    assert "Restarting" in selfdev.apply_self_update("add a thing") and restarted == [1]
    assert "jarvis/main.py" in selfdev.jarvis_codebase().replace("\\", "/")
