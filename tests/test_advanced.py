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


def test_swipe_detector_only_fires_on_deliberate_swipes():
    from jarvis.stark import SwipeDetector

    def sweep(det, x0, x1, y0=0.5, y1=0.5, secs=0.3, steps=8, start_open=True):
        out = None
        for i in range(steps + 1):
            f = i / steps
            r = det.update("Right", 10 + f * secs, x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, True, start_open)
            out = out or r
        return out
    assert sweep(SwipeDetector(), 0.25, 0.65) == "right"
    assert sweep(SwipeDetector(), 0.7, 0.3) == "left"
    assert sweep(SwipeDetector(), 0.4, 0.55) is None                    # too small (pushing, drawing)
    assert sweep(SwipeDetector(), 0.25, 0.65, secs=1.5) is None         # too slow
    assert sweep(SwipeDetector(), 0.5, 0.6, 0.2, 0.8) is None           # vertical
    assert sweep(SwipeDetector(), 0.25, 0.65, start_open=False) is None # didn't start from an open palm
    d = SwipeDetector()
    assert sweep(d, 0.25, 0.65) == "right" and sweep(d, 0.65, 0.25) is None   # cooldown: no double-switch


def test_ai_call_flow_restores_mic_and_hangs_up(monkeypatch, tmp_path):
    from jarvis import phonecall
    from jarvis.comms import whatsapp as WA
    from jarvis.tools.registry import Tier, get_tool
    monkeypatch.setattr(phonecall, "CALLS_DIR", tmp_path)
    monkeypatch.setattr(phonecall, "OtherAppsMuted", lambda: type("Q", (), {"refresh": lambda s: None, "restore": lambda s: None})())
    monkeypatch.setattr(phonecall, "find_cable", lambda: (0, "cable"))
    monkeypatch.setattr(phonecall, "capture_defaults", lambda: {0: "mic", 1: "mic", 2: "mic"})
    switched, hung = [], []
    monkeypatch.setattr(phonecall, "set_capture_default", switched.append)
    monkeypatch.setattr(phonecall, "call_state", lambda: "connected")
    monkeypatch.setattr(phonecall, "hang_up", lambda: hung.append(1))
    monkeypatch.setattr(WA, "call", lambda n, video=False: "calling")
    replies = iter(["Could you send the notes?", "Thanks, bye! [END]"])
    monkeypatch.setattr(phonecall, "_brain", lambda system, history: next(replies, "Summary: he'll send them."))
    monkeypatch.setattr(phonecall, "_brain_stream", lambda system, history: iter([phonecall._brain(system, history)]))
    heard = iter(["Hello?", "Sure, sending now."])

    class Line:
        def __init__(self, dev): self.said = []
        def close(self): pass
        def say(self, t, prepared=None, stop=None): self.said.append(t)
        def play_async(self, prepared):
            import threading
            t = threading.Thread(target=lambda: None); t.start(); return t
        def speak_stream(self, deltas, stop=None, after=None, first_fix=None):
            text = ''.join(deltas)
            self.said.append(text.replace('[END]', '').strip())
            return text.replace('[END]', '').strip(), False, '[END]' in text
        @staticmethod
        def synth(t): return (None, 0)
        def listen(self, start_timeout, **k): return next(heard, "")
    monkeypatch.setattr(phonecall, "Line", Line)
    res = phonecall.run_call("Chinmay", "91999", "ask for the notes", owner="Vishnu")
    assert res["outcome"] == "done" and hung and not phonecall.ACTIVE.is_set()
    assert switched == ["cable", {0: "mic", 1: "mic", 2: "mic"}]          # mic switched for the call, then restored
    assert res["transcript"][0] == ("Chinmay", "Hello?") and "[END]" not in res["transcript"][-1][1]
    import jarvis.tools.calling  # noqa: F401  (registers ai_call)
    from jarvis.tools import comms
    monkeypatch.setattr(comms, "resolve_once", lambda who: (comms.K.Contact("Chinmay", "919999"), ""))
    assert get_tool("ai_call").tier_for({"contact": "Chinmay"}) == Tier.CONFIRM               # every call needs the user's yes
    monkeypatch.setattr(phonecall, "find_cable", lambda: (None, None))
    assert "VB-CABLE" in phonecall.run_call("X", "1", "y")["summary"]


def _fake_call(monkeypatch, tmp_path, heard_lines, on_listen=None):
    from jarvis import phonecall
    from jarvis.comms import whatsapp as WA
    monkeypatch.setattr(phonecall, "CALLS_DIR", tmp_path)
    monkeypatch.setattr(phonecall, "OtherAppsMuted", lambda: type("Q", (), {"refresh": lambda s: None, "restore": lambda s: None})())
    monkeypatch.setattr(phonecall, "find_cable", lambda: (0, "cable"))
    monkeypatch.setattr(phonecall, "capture_defaults", lambda: {0: "mic", 1: "mic", 2: "mic"})
    monkeypatch.setattr(phonecall, "set_capture_default", lambda ids: None)
    monkeypatch.setattr(phonecall, "call_state", lambda: "active")
    monkeypatch.setattr(phonecall, "hang_up", lambda: True)
    monkeypatch.setattr(WA, "call", lambda n, video=False: "calling")
    monkeypatch.setattr(phonecall, "_brain", lambda system, history: "Could you send the DBMS notes?")
    monkeypatch.setattr(phonecall, "_brain_stream", lambda system, history: iter(["Could you send the DBMS notes?"]))
    heard = iter(heard_lines)

    class Line:
        def __init__(self, dev): self.said = []
        def close(self): pass
        def say(self, t, prepared=None, stop=None): self.said.append(t)
        def play_async(self, prepared):
            import threading
            t = threading.Thread(target=lambda: None); t.start(); return t
        def speak_stream(self, deltas, stop=None, after=None, first_fix=None):
            text = ''.join(deltas)
            self.said.append(text.replace('[END]', '').strip())
            return text.replace('[END]', '').strip(), False, '[END]' in text
        @staticmethod
        def synth(t): return (None, 0)
        def listen(self, start_timeout, abort=None, **k):
            if on_listen:
                on_listen()
            return next(heard, "")
    monkeypatch.setattr(phonecall, "Line", Line)
    return phonecall


def test_ai_call_can_be_cut_by_the_user(monkeypatch, tmp_path):
    calls = []
    phonecall = None

    def cut_on_second_listen():
        calls.append(1)
        if len(calls) == 2:
            phonecall.ABORT.set()      # the user says "cut the call" while waiting for her answer
    phonecall = _fake_call(monkeypatch, tmp_path, ["Hello?"], cut_on_second_listen)
    res = phonecall.run_call("Mumma", "91999", "ask for the notes", owner="Vishnu")
    assert res["outcome"] == "cancelled by you" and "Nothing was agreed" in res["summary"]
    assert not phonecall.ABORT.is_set() and not phonecall.ACTIVE.is_set()
    assert phonecall.CALL_STOP.search("Jarvis, cut the call") and phonecall.CALL_STOP.search("hang up")
    assert phonecall.CALL_STOP.search("end this call now") and not phonecall.CALL_STOP.search("call me later")


def test_ai_call_never_invents_an_agreement(monkeypatch, tmp_path):
    phonecall = _fake_call(monkeypatch, tmp_path, ["Hello?"])   # picks up, then silence
    res = phonecall.run_call("Mumma", "91999", "ask for the notes", owner="Vishnu")
    assert res["outcome"] == "no response"
    assert "didn't say anything" in res["summary"] and "Nothing was agreed" in res["summary"]
    from jarvis.voice.session import is_echo
    assert is_echo("On it, boss.", ["On it, boss."])   # JARVIS's own room voice is never taken as a pick-up


def test_pressing_a_button_that_never_returns_does_not_freeze_jarvis():
    import time
    from jarvis.comms import uia

    class Blocking:   # WhatsApp's call button: Invoke() only returns when the call ends
        def QueryInterface(self, iface): return self
        def Invoke(self): time.sleep(30)

    class Element:
        def GetCurrentPattern(self, pid): return Blocking()

    t = time.monotonic()
    assert uia.press(Element(), timeout=1.0) is True
    assert time.monotonic() - t < 2.5


def test_call_acknowledgement_fits_what_they_said():
    from jarvis.phonecall import ack_kind
    assert ack_kind("Which notes does he need?") == "question"
    assert ack_kind("who is this") == "question"
    assert ack_kind("No, I'm busy right now.") == "negative"
    assert ack_kind("Sure, I'll send them tonight.") == "neutral"
