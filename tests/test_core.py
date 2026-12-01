"""Core tests: tool schemas, permission gate and the agent loop (with a fake Claude client)."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Literal

import pytest

from jarvis.brain import permissions
from jarvis.brain.agent import Agent, Callbacks
from jarvis.brain.permissions import PermissionGate
from jarvis.config import Config
from jarvis.tools.registry import Tier, Tool, _schema_from_function, validate_args


# ---------------------------------------------------------------- registry

def sample(level: int, mode: Literal["a", "b"] = "a", tags: list[str] = [], loud: bool = False) -> str:  # noqa: B006
    """Do a sample thing.

    Args:
        level: How much, 0-100.
        mode: Which mode.
    """
    return f"{level}{mode}"


def make_tool(tier=Tier.SAFE, fn=sample, confirm=None) -> Tool:
    desc, schema = _schema_from_function(fn)
    return Tool(fn.__name__, fn, desc, schema, tier, confirm)


def test_schema_from_type_hints_and_docstring():
    desc, schema = _schema_from_function(sample)
    assert desc == "Do a sample thing."
    assert schema["required"] == ["level"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["level"] == {"type": "integer", "description": "How much, 0-100."}
    assert schema["properties"]["mode"]["enum"] == ["a", "b"]
    assert schema["properties"]["tags"]["type"] == "array"
    assert schema["properties"]["loud"]["type"] == "boolean"


@pytest.mark.parametrize("args,ok", [
    ({"level": 5}, True),
    ({"level": 5, "mode": "b", "tags": ["x"], "loud": True}, True),
    ({}, False),                       # missing required
    ({"level": "5"}, False),           # wrong type
    ({"level": True}, False),          # bool is not an int here
    ({"level": 5, "mode": "c"}, False),  # not in enum
    ({"level": 5, "extra": 1}, False),   # unknown key
    ({"level": 5, "tags": [1]}, False),  # wrong item type
    ("not a dict", False),
])
def test_validate_args(args, ok):
    assert (validate_args(make_tool(), args) is None) is ok


def test_all_registered_tools_have_valid_schemas():
    from jarvis.tools import load_tools

    tools = load_tools(Config())
    names = [t.name for t in tools]
    assert {"open_app", "close_app", "set_volume", "find_files", "power_action", "get_datetime"} <= set(names)
    assert len(names) == len(set(names))
    for t in tools:
        assert t.description, t.name
        assert t.input_schema["additionalProperties"] is False


def test_open_path_tier_depends_on_extension():
    from jarvis.tools import load_tools
    from jarvis.tools.registry import get_tool

    load_tools(Config())
    t = get_tool("open_path")
    assert t.tier_for({"path": "C:/notes/report.pdf"}) is Tier.SAFE
    assert t.tier_for({"path": "C:/Downloads/setup.EXE"}) is Tier.CONFIRM


# ---------------------------------------------------------------- permissions

def gate(confirm=True, pin="1234"):
    asked = []

    def c(action):
        asked.append(action)
        return confirm

    return PermissionGate(confirm=c, ask_pin=lambda: pin), asked


def test_safe_runs_without_asking():
    g, asked = gate()
    assert g.check(make_tool(Tier.SAFE), {"level": 1})[0] is True
    assert asked == []


def test_confirm_asks_and_respects_answer():
    g, asked = gate(confirm=True)
    t = make_tool(Tier.CONFIRM, confirm="Set level to {level}")
    assert g.check(t, {"level": 7})[0] is True
    assert asked == ["Set level to 7"]
    g2, _ = gate(confirm=False)
    allowed, reason = g2.check(t, {"level": 7})
    assert allowed is False and "declined" in reason


def test_blocked_never_runs():
    g, asked = gate(confirm=True)
    assert g.check(make_tool(Tier.BLOCKED), {"level": 1})[0] is False
    assert asked == []


def test_verify_needs_correct_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(permissions, "PIN_FILE", tmp_path / "pin.hash")
    t = make_tool(Tier.VERIFY)
    g, _ = gate(pin="1234")
    assert g.check(t, {"level": 1})[0] is False  # no PIN set yet
    permissions.set_pin("1234")
    assert g.check(t, {"level": 1})[0] is True
    g_wrong, _ = gate(pin="9999")
    assert g_wrong.check(t, {"level": 1})[0] is False


# ---------------------------------------------------------------- agent loop (fake client)

class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for block in self.message.content:
            if block.type == "text":
                yield NS(type="text", text=block.text)

    def get_final_message(self):
        return self.message


class FakeClient:
    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.beta = NS(messages=NS(stream=self._stream))

    def _stream(self, **params):
        self.requests.append({**params, "messages": list(params["messages"])})
        return FakeStream(self.turns.pop(0))


def msg(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop, usage=NS(input_tokens=10, cache_read_input_tokens=0,
                                                              cache_creation_input_tokens=0))


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, name, args):
    return NS(type="tool_use", id=id_, name=name, input=args)


def make_agent(turns, tools, confirm=True, mode="auto"):
    calls = []

    def fn(level: int) -> str:
        """Set the level.

        Args:
            level: Level.
        """
        calls.append(level)
        return f"level={level}"

    desc, schema = _schema_from_function(fn)
    tool = Tool("set_level", fn, desc, schema, tools, "Set level to {level}")
    g, _ = gate(confirm=confirm)
    client = FakeClient(turns)
    out = []
    agent = Agent(cfg=Config(web_search=False, mode=mode), tools=[tool], gate=g,
                  callbacks=Callbacks(on_text=out.append), client=client)
    return agent, client, calls, out


@pytest.fixture(autouse=True)
def no_audit(monkeypatch):
    monkeypatch.setattr("jarvis.brain.agent.audit", lambda *a, **k: None)


def test_plain_reply_streams_text():
    agent, client, calls, out = make_agent([msg(text("Hello, sir."))], Tier.SAFE)
    assert agent.ask("hi") == "Hello, sir."
    assert out == ["Hello, sir."]
    req = client.requests[0]
    assert req["model"] == "claude-haiku-5-5"            # hybrid starts on the fast model
    assert req["output_config"] == {"effort": "low"}
    assert "fallbacks" not in req and "betas" not in req  # Haiku has no server-side fallback


def test_empty_reply_recovers_in_a_fresh_conversation():
    agent, client, calls, out = make_agent([msg(text("Earlier answer.")), msg(), msg(text("Hmm, honestly it's great."))], Tier.SAFE)
    agent.ask("earlier question")
    assert agent.ask("how is the movie?") == "Hmm, honestly it's great."   # 2nd call came back empty: retried
    retry = client.requests[2]["messages"]
    assert len(retry) == 1 and "how is the movie?" in retry[0]["content"]   # clean conversation, same question


def test_tool_call_runs_and_result_is_sent_back():
    turns = [msg(text("On it."), tool_use("t1", "set_level", {"level": 3}), stop="tool_use"),
             msg(text("Done."))]
    agent, client, calls, out = make_agent(turns, Tier.SAFE)
    agent.ask("set level 3")
    assert calls == [3]
    results = client.requests[1]["messages"][-1]["content"]
    assert results[0]["tool_use_id"] == "t1" and results[0]["content"] == "level=3"
    assert "is_error" not in results[0]


def test_declined_confirmation_does_not_run_tool():
    turns = [msg(tool_use("t1", "set_level", {"level": 9}), stop="tool_use"), msg(text("Very well."))]
    agent, client, calls, _ = make_agent(turns, Tier.CONFIRM, confirm=False)
    agent.ask("set level 9")
    assert calls == []
    result = client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "declined" in result["content"]


def test_invalid_input_is_reported_not_run():
    turns = [msg(tool_use("t1", "set_level", {"level": "high"}), stop="tool_use"), msg(text("Sorry."))]
    agent, client, calls, _ = make_agent(turns, Tier.SAFE)
    agent.ask("x")
    assert calls == []
    assert "Invalid input" in client.requests[1]["messages"][-1]["content"][0]["content"]


def test_tool_exception_becomes_error_result():
    turns = [msg(tool_use("t1", "set_level", {"level": 1}), stop="tool_use"), msg(text("It failed."))]
    agent, client, _, _ = make_agent(turns, Tier.SAFE)
    agent._by_name["set_level"].func = lambda level: 1 / 0
    agent.ask("x")
    result = client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "ZeroDivisionError" in result["content"]


def test_step_limit_stops_runaway_loops_and_keeps_history_valid():
    loop_turn = msg(tool_use("t", "set_level", {"level": 1}), stop="tool_use")
    agent, client, calls, _ = make_agent([loop_turn] * 50, Tier.SAFE)
    agent.cfg.max_tool_steps = 3
    agent.ask("loop")
    assert len(client.requests) == 4
    # every tool_use in history has a matching tool_result
    last = agent.messages[-1]
    assert last["role"] == "user" and last["content"][0]["type"] == "tool_result"


def test_interrupted_tool_call_is_closed_on_next_request():
    agent, client, _, _ = make_agent([msg(text("Hi."))], Tier.SAFE)
    agent.messages = [{"role": "user", "content": "x"},
                      {"role": "assistant", "content": [tool_use("t9", "set_level", {"level": 1})]}]
    agent.ask("hello again")
    sent = client.requests[0]["messages"]
    assert sent[2]["content"][0]["tool_use_id"] == "t9"
    assert sent[3] == {"role": "user", "content": "hello again"}


# ---------------------------------------------------------------- hybrid routing

def test_escalation_switches_to_smart_model_for_rest_of_request():
    turns = [msg(tool_use("e1", "escalate_to_expert", {"reason": "planning"}), stop="tool_use"),
             msg(text("Here is your plan.")),
             msg(text("Hello again."))]
    escalated = []
    agent, client, _, _ = make_agent(turns, Tier.SAFE)
    agent.callbacks.on_escalate = lambda model, reason: escalated.append((model, reason))
    agent.ask("plan my project")
    first, second = client.requests[0], client.requests[1]
    assert first["model"] == "claude-haiku-5-5" and second["model"] == "claude-opus-5-5"
    assert second["output_config"] == {"effort": "medium"}
    assert second["fallbacks"] == "default"
    # same system prompt on both models, or the API rejects Haiku's thinking blocks on Opus
    assert second["system"] == first["system"]
    assert "Handed over" in str(second["messages"][-1]["content"])
    assert escalated == [("claude-opus-5-5", "planning")]
    assert agent.last_stats.models == ["claude-haiku-5-5", "claude-opus-5-5"]
    # the tool list is identical on both models (keeps cache + thinking valid)
    assert first["tools"] == second["tools"]
    # the next request starts on the fast model again
    agent.ask("hi")
    assert client.requests[2]["model"] == "claude-haiku-5-5"


def test_fast_mode_refuses_escalation():
    turns = [msg(tool_use("e1", "escalate_to_expert", {"reason": "x"}), stop="tool_use"), msg(text("Doing my best."))]
    agent, client, _, _ = make_agent(turns, Tier.SAFE, mode="fast")
    agent.ask("plan")
    assert [r["model"] for r in client.requests] == ["claude-haiku-5-5", "claude-haiku-5-5"]
    assert "switched off" in client.requests[1]["messages"][-1]["content"][0]["content"]


def test_smart_mode_starts_on_expert():
    agent, client, _, _ = make_agent([msg(text("Hi."))], Tier.SAFE, mode="smart")
    agent.ask("hi")
    assert client.requests[0]["model"] == "claude-opus-5-5"


# ---------------------------------------------------------------- cost meter

def test_call_cost_math():
    from jarvis.brain.costs import call_cost

    u = NS(input_tokens=1_000_000, output_tokens=1_000_000, cache_creation_input_tokens=0,
           cache_read_input_tokens=0, server_tool_use=NS(web_search_requests=2))
    assert call_cost("claude-opus-5-5", u) == pytest.approx(4 + 20 + 0.02)
    small = NS(input_tokens=2_000, output_tokens=500, cache_creation_input_tokens=0,
               cache_read_input_tokens=10_000, server_tool_use=None)
    # Haiku: 2K*0.10 + 10K*0.01 + 0.5K*0.50 per million
    assert call_cost("claude-haiku-5-5", small) == pytest.approx((200 + 100 + 250) / 1_000_000)
    big = NS(input_tokens=150_000, output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    assert call_cost("claude-haiku-5-5", big) == pytest.approx(150_000 * 0.50 / 1_000_000)  # long-prompt rate
    assert call_cost("some-unknown-model", small) is None


def test_ledger_persists_all_time_total(tmp_path, monkeypatch):
    from jarvis.brain import costs

    monkeypatch.setattr(costs, "USAGE_FILE", tmp_path / "usage.json")
    stats = costs.RequestStats()
    stats.add("claude-haiku-5-5", NS(input_tokens=50_000, output_tokens=0))
    costs.CostLedger().record(stats)
    ledger2 = costs.CostLedger()
    assert ledger2.all_time["total_usd"] == pytest.approx(50_000 * 0.10 / 1_000_000)
    assert ledger2.all_time["requests"] == 1
