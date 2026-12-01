"""Self-configuration, Stark mode logic, CodeAct, document search and background tasks."""

import json
from datetime import datetime, timedelta

import pytest

from jarvis.tools.registry import Tier, get_tool


@pytest.fixture()
def config_copy(tmp_path, monkeypatch):
    """Point the settings tools at a copy of config.yaml, so tests never change the real one."""
    from jarvis.config import ROOT
    from jarvis.tools import settings
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_FILE", cfg_file)
    changes = []
    monkeypatch.setattr(settings, "ON_CHANGE", lambda k, v: changes.append((k, v)))
    return cfg_file, changes


def test_set_any_config_value_and_view(config_copy):
    from jarvis.tools import settings
    cfg_file, changes = config_copy
    assert "Saved voice.max_request_seconds = 25" in settings.set_config_value("voice", "max_request_seconds", "25")
    assert "max_request_seconds: 25" in cfg_file.read_text(encoding="utf-8")
    assert "can't edit" in settings.set_config_value("secrets", "x", "1")
    assert "max_request_seconds: 25" in settings.view_settings("voice")


def test_hud_keep_open_and_close(config_copy):
    from jarvis.events import bus
    from jarvis.tools import settings
    cfg_file, changes = config_copy
    seen = []
    bus.subscribe(lambda e: seen.append(e) if e["type"] == "hud_window" else None)
    assert "stay open" in settings.hud_window("keep_open")
    assert ("hide_hud_when_idle", False) in changes
    assert "hide_when_idle: false" in cfg_file.read_text(encoding="utf-8")
    settings.hud_window("hide")
    assert seen[-1]["action"] == "hide"


def test_brain_switch_phrases():
    from jarvis.main import BRAIN_SWITCH
    for s, want in [("switch to claude opus", "opus"), ("Switch to Claude Opus 5.5.", "Opus"), ("use haiku", "haiku"),
                    ("always use opus", "opus"), ("go back to hybrid mode", "hybrid")]:
        assert BRAIN_SWITCH.match(s).group("m") == want, s
    assert not BRAIN_SWITCH.match("switch to chrome")


def test_stark_gesture_debounce_and_pinch_hysteresis():
    from jarvis.stark import Hand
    h = Hand()
    assert h.update("Open_Palm", 1.0) is None and h.update("Open_Palm", 1.0) is None
    assert h.update("Open_Palm", 1.0) == "Open_Palm"        # stable after 3 frames
    assert h.update("Closed_Fist", 1.0) is None              # one odd frame doesn't flip it
    h.update("Open_Palm", 0.3)
    assert h.pinched                                         # pinch closes below 0.33
    h.update("Open_Palm", 0.45)
    assert h.pinched                                         # ...and stays until above 0.5
    h.update("Open_Palm", 0.6)
    assert not h.pinched


def test_hologram_model_validates_and_emits(monkeypatch):
    from jarvis import stark
    from jarvis.events import bus
    from jarvis.tools import ironman
    monkeypatch.setattr(stark.ENGINE, "start", lambda mode="repulsor": "on")   # no camera in tests
    seen = []
    bus.subscribe(lambda e: seen.append(e) if e["type"] == "hologram" else None)
    assert "shape must be" in ironman.hologram_model("x", json.dumps([{"shape": "blob"}]))
    assert "needs radius" in ironman.hologram_model("x", json.dumps([{"shape": "cylinder", "height": 3}]))
    ok = ironman.hologram_model("stand", json.dumps([{"shape": "box", "size": [80, 6, 70], "pos": [0, 3, 0]}]))
    assert "hologram is up" in ok and seen[-1]["parts"][0]["size"] == [80, 6, 70]


def test_run_python_codeact_runs_and_hides_secrets(monkeypatch, tmp_path):
    from jarvis.tools import agentic
    monkeypatch.setattr(agentic, "CODE_DIR", tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    assert get_tool("run_python").tier_for({}) == Tier.CONFIRM
    out = agentic.run_python("import os\nprint(sum(range(101)))\nprint(os.environ.get('ANTHROPIC_API_KEY'))", "add")
    assert "5050" in out and "sk-test-secret" not in out and "None" in out
    err = agentic.run_python("raise ValueError('boom')", "fail")
    assert "boom" in err and "Exit code 1" in err


def test_document_index_finds_content(monkeypatch, tmp_path):
    from jarvis import docindex
    from jarvis.tools import files
    monkeypatch.setattr(docindex, "DB", tmp_path / "idx.db")
    docs = tmp_path / "Docs"
    docs.mkdir()
    (docs / "os-notes.md").write_text("Round robin scheduling gives each process a time quantum.", encoding="utf-8")
    (docs / "recipe.txt").write_text("Paneer butter masala with cream.", encoding="utf-8")
    monkeypatch.setattr(files, "SEARCH_ROOTS", [str(docs)])
    assert docindex.update(30)[0] == 2
    hits = docindex.search("round robin quantum")
    assert hits and hits[0]["title"] == "os-notes" and "«" in hits[0]["snippet"]
    assert docindex.update(30)[0] == 0   # unchanged files aren't re-read


def test_background_task_runs_remembers_and_stays_quiet(monkeypatch, tmp_path):
    from jarvis.tools import agentic, reminders
    monkeypatch.setattr(reminders, "FILE", tmp_path / "r.json")
    monkeypatch.setattr(reminders, "ensure_running", lambda: None)
    alerts, runs = [], []
    monkeypatch.setattr(reminders, "ALERT_SINK", alerts.append)
    answers = iter(["Price is 79,999 rupees.", "[nothing new]"])
    monkeypatch.setattr(reminders, "TASK_RUNNER", lambda item: (runs.append(dict(item)), next(answers))[1])
    out = agentic.schedule_task("check the iPhone price", "+0", every_minutes=60, notify="on_change")
    assert "every 60 minutes" in out
    item = reminders._load()[0]
    reminders._run_task(item)
    assert alerts and "79,999" in alerts[-1]["speak"]
    reminders._run_task(reminders._load()[0])
    assert len(alerts) == 1                                    # "[nothing new]" isn't announced
    assert "79,999" in runs[-1].get("last_result", "")         # second run saw the first result
    assert "every 60 min" in reminders.list_reminders()
