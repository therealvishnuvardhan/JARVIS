"""Local brain (Ollama) switching and its tool loop, plus the Kokoro voice helpers."""

from types import SimpleNamespace

import numpy as np

from jarvis.brain.costs import RequestStats, call_cost, display_name
from jarvis.brain.local import LOCAL_TOOLS, LocalBrain
from jarvis.config import Config
from jarvis.main import LOCAL_OFF, LOCAL_ON


def test_mode_phrases():
    for s in ("Switch to local mode", "go local", "Jarvis, switch to the local model.", "use the local brain",
              "switch to offline mode", "local mode on"):
        assert LOCAL_ON.match(s), s
    for s in ("switch back to Claude", "go back to cloud mode", "use Claude", "switch to smart mode", "local mode off"):
        assert LOCAL_OFF.match(s), s
    for s in ("switch to the local branch in git", "open local disk", "what's the local time", "call Claude"):
        assert not LOCAL_ON.match(s) and not LOCAL_OFF.match(s), s


def test_local_costs_nothing_and_is_named():
    assert call_cost("local:qwen3:4b", None) == 0.0
    assert display_name("local:qwen3:4b") == "Local qwen3:4b"


class FakeAgent:
    def __init__(self):
        self.tools = [SimpleNamespace(name=n, description="d", input_schema={"type": "object", "properties": {}})
                      for n in ("open_app", "start_project", "get_datetime")]
        self.ran = []
        self.callbacks = SimpleNamespace(on_text=lambda t: None)

    def _run_tool(self, block):
        self.ran.append((block.name, block.input))
        return {"type": "tool_result", "tool_use_id": block.id, "content": "Chrome is open."}


def test_local_tool_loop():
    brain = LocalBrain(Config(user_name="Vishnu"), "http://x", "qwen3:4b")
    turns = iter([
        ("", [{"function": {"name": "open_app", "arguments": {"name": "chrome"}}}], {"prompt_eval_count": 900, "eval_count": 12}),
        ("Chrome's up.", [], {"prompt_eval_count": 950, "eval_count": 5}),
    ])
    sent_tools = []
    brain._turn = lambda tools, on_text: (sent_tools.append([t["function"]["name"] for t in tools]), next(turns))[1]
    assert brain.system.endswith("/no_think")
    agent, stats = FakeAgent(), RequestStats()
    assert brain.ask(agent, "open chrome", stats) == "Chrome's up."
    assert agent.ran == [("open_app", {"name": "chrome"})]
    assert "start_project" not in sent_tools[0]          # heavy tools stay with Claude
    assert stats.calls == 2 and stats.models == ["local:qwen3:4b"] and stats.cost == 0
    assert [m["role"] for m in brain.messages] == ["user", "assistant", "tool", "assistant"]
    assert "open_app" in LOCAL_TOOLS


def test_kokoro_blend_spec(monkeypatch):
    from jarvis.voice import tts
    styles = {"bm_george": np.ones((2, 3), np.float32), "bm_lewis": np.zeros((2, 3), np.float32)}
    monkeypatch.setattr(tts, "kokoro", lambda: SimpleNamespace(get_voice_style=lambda n: styles[n]))
    assert tts.kokoro_style("bm_george") == "bm_george"
    blend = tts.kokoro_style("bm_george:0.75,bm_lewis:0.25")
    assert np.allclose(blend, 0.75)


def test_banner_and_switch_phrases_for_local_mode():
    from jarvis.config import load_config
    from jarvis.main import LOCAL_OFF, LOCAL_ON, _mode_text
    cfg = load_config()
    for mode in ("auto", "fast", "smart", "local", "something-else"):
        assert _mode_text(cfg, mode)   # regression: "local" saved in config.yaml crashed start-up
    assert LOCAL_ON.match("Shift to local model.")
    assert LOCAL_OFF.match("Switch back to Claude Haiku 5.5")


def test_local_failure_falls_back_to_claude(monkeypatch):
    from jarvis.brain import local
    from jarvis.brain.agent import Agent, Callbacks
    from jarvis.brain.permissions import PermissionGate
    from jarvis.config import load_config
    cfg = load_config()
    notices = []
    ag = Agent(cfg=cfg, tools=[], gate=PermissionGate(lambda a: True, lambda: ""),
               callbacks=Callbacks(on_notice=notices.append))
    ag.mode = "local"

    def broken(*a, **k):
        raise local.LocalUnavailable("model 'x' not found")
    monkeypatch.setattr(ag.local_brain(), "ask", broken)
    monkeypatch.setattr(Agent, "_stream_turn", lambda self, model, parts: (parts.append("hi from claude"), None)[1])
    try:
        ag.ask("hello")
    except Exception:
        pass   # the stubbed Claude turn returns no message object; we only care that it got there
    assert ag.mode != "local" and notices and "Claude" in notices[0]
