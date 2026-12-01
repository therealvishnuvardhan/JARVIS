"""JARVIS changing its own settings and HUD layout, memory, documents, focus mode."""

import json

import pytest

from jarvis import memory
from jarvis.tools import settings


@pytest.fixture
def cfgfile(tmp_path, monkeypatch):
    f = tmp_path / "config.yaml"
    f.write_text("assistant:\n  name: JARVIS\n  user_title: sir          # how JARVIS addresses you\n  user_name: Vishnu\n\n"
                 "hud:\n  theme: reactor\n", encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_FILE", f)
    monkeypatch.setattr(settings, "LAYOUT_FILE", tmp_path / "layout.json")
    monkeypatch.setattr(settings, "CFG", None)
    return f


def test_call_me_boss_keeps_comments(cfgfile):
    seen = []
    settings.ON_CHANGE = lambda k, v: seen.append((k, v))
    out = settings.change_setting("what_to_call_me", "boss")
    text = cfgfile.read_text(encoding="utf-8")
    assert "user_title: boss # how JARVIS addresses you" in text and "Saved" in out
    assert seen == [("what_to_call_me", "boss")]
    settings.change_setting("hud_theme", "hologram")
    settings.change_setting("focus_mode", "off")          # a new key is added to its section
    import yaml
    data = yaml.safe_load(cfgfile.read_text(encoding="utf-8"))
    assert data["hud"] == {"theme": "hologram", "focus_mode": False}
    settings.ON_CHANGE = lambda k, v: None


def test_hud_layout_moves(cfgfile):
    settings.customize_hud("clock", "move_down")
    lay = json.loads(settings.LAYOUT_FILE.read_text())
    assert lay["right"][:2] == ["weather", "clock"]
    settings.customize_hud("gpu", "move_to_right_column")
    settings.customize_hud("ticker", "hide")
    lay = json.loads(settings.LAYOUT_FILE.read_text())
    assert "gpu" in lay["right"] and "gpu" not in lay["left"] and lay["hidden"] == ["ticker"]
    assert "fixed place" in settings.customize_hud("neural", "move_up")
    settings.customize_hud("cpu", "reset_all")
    assert settings.load_layout() == settings.DEFAULT_LAYOUT


def test_memory_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "DB", tmp_path / "m.db")
    memory.remember("Vishnu's sister is Priya")
    memory.remember("Vishnu prefers dark mode")
    memory.remember("Vishnu's sister is Priya")             # no duplicates
    assert [f[1] for f in memory.recall("sister")] == ["Vishnu's sister is Priya"]
    assert "dark mode" in memory.context_note()
    memory.log_turn("how's ramayana", "Hmm, from what I'm seeing it's getting great reviews.")
    assert memory.past_conversations("ramayana")[0][1] == "how's ramayana"
    assert memory.forget("dark mode") == 1


def test_docx_and_md_documents(tmp_path, monkeypatch):
    from jarvis.tools import docs
    events = []
    monkeypatch.setattr(docs, "DOCS_DIR", tmp_path)
    monkeypatch.setattr(docs.bus, "emit", lambda t, **k: events.append((t, k)))
    out = docs.create_document("OS Notes", "# OS Notes\n\n## Scheduling\n- **FCFS**: simple\n1. Round robin\n", "docx")
    assert (tmp_path / "OS-Notes.docx").exists() and "Saved" in out
    docs.create_document("OS Notes", "text", "md")
    assert (tmp_path / "OS-Notes.md").exists()
    assert events[0][0] == "document" and events[0][1]["format"] == "docx"


def test_focus_mode_meeting_titles():
    from jarvis.hud.window import MEETING_TITLE
    for t in ("Zoom Meeting", "Meet - abc-defg-hij", "Weekly sync | Microsoft Teams meeting", "Discord | Voice Connected"):
        assert MEETING_TITLE.search(t), t
    for t in ("Antigravity IDE", "YouTube - Google Chrome", "WhatsApp"):
        assert not MEETING_TITLE.search(t), t
