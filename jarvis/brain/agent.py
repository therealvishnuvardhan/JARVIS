"""The brain: a streaming Claude agent loop over JARVIS's tools, with a hybrid fast/smart model.

One call to Agent.ask() handles one user request end to end: Claude replies (streamed as it is
written), calls tools, sees their results, and continues until it has finished.

Hybrid routing (mode "auto"): every request starts on the fast model (Haiku). If the request needs
deep thinking, the fast model calls the internal `escalate_to_expert` tool and the rest of that
request runs on the smart model (Opus). The next request starts on the fast model again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

import anthropic

from jarvis.brain.costs import RequestStats
from jarvis.brain.permissions import PermissionGate
from jarvis.brain.persona import system_prompt
from jarvis.config import Config
from jarvis.log import audit
from jarvis.tools.registry import Tool, validate_args

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that support the server-side refusal fallback (Haiku 5.5 does not).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}
MAX_HISTORY_INPUT_TOKENS = 150_000  # start a fresh conversation beyond this
MAX_RESULT_CHARS = 20_000

ESCALATE = "escalate_to_expert"
ESCALATE_TOOL = {
    "name": ESCALATE,
    "description": ("Hand the current request to JARVIS's expert model, which is slower but much more capable. "
                    "Call this first, before any other tool, when the request needs deep thinking: planning, "
                    "coding, debugging, long writing, analysis or careful multi-step work."),
    "input_schema": {
        "type": "object",
        "properties": {"reason": {"type": "string", "description": "A few words on why the request needs the expert."}},
        "required": ["reason"],
        "additionalProperties": False,
    },
}


@dataclass
class Callbacks:
    on_text: Callable[[str], None] = lambda text: None                      # streamed reply text
    on_tool_start: Callable[[str, dict], None] = lambda name, args: None    # a tool is about to run
    on_tool_end: Callable[[str, str, bool], None] = lambda name, result, ok: None
    on_notice: Callable[[str], None] = lambda msg: None                     # system notices
    on_escalate: Callable[[str, str], None] = lambda model, reason: None    # switched to the smart model


@dataclass
class Agent:
    cfg: Config
    tools: list[Tool]
    gate: PermissionGate
    callbacks: Callbacks = field(default_factory=Callbacks)
    client: Any = None
    messages: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.client = self.client or anthropic.Anthropic()
        self._by_name = {t.name: t for t in self.tools}
        self.mode = self.cfg.mode
        self.last_stats = RequestStats()
        self._pending_reset = False
        # One system prompt for both models, built once. Changing it mid-conversation (or using a
        # different one per model) invalidates earlier thinking and the API rejects the request.
        self._system = system_prompt(self.cfg)
        # The tool list never changes during a conversation (changing it would invalidate the cache
        # and earlier thinking). The escalation tool is always present; it just does nothing on the
        # smart model or in fast/smart-only modes.
        self._api_tools = [t.api_definition() for t in self.tools] + [ESCALATE_TOOL]
        if self.cfg.web_search:
            self._api_tools.append({"type": "web_search_20250305", "name": "web_search", "max_uses": 5})

    # ------------------------------------------------------------ request params

    def _effort(self, model: str) -> str:
        return self.cfg.smart_effort if model == self.cfg.smart_model else self.cfg.fast_effort

    def _params(self, model: str) -> dict[str, Any]:
        params: dict[str, Any] = dict(
            model=model,
            max_tokens=self.cfg.max_tokens,
            system=self._system,
            tools=self._api_tools,
            messages=self.messages,
            output_config={"effort": self._effort(model)},
            cache_control={"type": "ephemeral"},  # caches system + tools + conversation so far
        )
        if self.cfg.refusal_fallback and model in FALLBACK_MODELS:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    def reset(self) -> None:
        self.messages.clear()

    def starting_model(self) -> str:
        return self.cfg.smart_model if self.mode == "smart" else self.cfg.fast_model

    # ------------------------------------------------------------ main loop

    def ask(self, user_text: str) -> str:
        """Run one request to completion. Returns the full reply text. Cost is in self.last_stats."""
        self._close_dangling_tool_calls()
        self.messages.append({"role": "user", "content": user_text})
        self.last_stats = stats = RequestStats()
        model = self.starting_model()
        reply_parts: list[str] = []

        for _ in range(self.cfg.max_tool_steps + 1):
            response = self._stream_turn(model, reply_parts)
            stats.add(getattr(response, "model", None) or model, getattr(response, "usage", None))
            self.messages.append({"role": "assistant", "content": response.content})
            self._check_length(response)

            if response.stop_reason == "pause_turn":  # long server-side web search; let it continue
                continue
            if response.stop_reason == "refusal":
                self.callbacks.on_notice("I'm afraid I can't help with that one.")
                break

            tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            if not tool_uses:
                break
            if response.stop_reason == "max_tokens":
                self.callbacks.on_notice("My reply was cut off before I could finish that action.")
                break

            results = []
            for block in tool_uses:
                if block.name == ESCALATE:
                    result, model = self._escalate(block, model)
                    results.append(result)
                else:
                    results.append(self._run_tool(block))
            self.messages.append({"role": "user", "content": results})
            reply_parts.append("\n")
        else:
            self.callbacks.on_notice("I've hit my limit of steps for one request. Shall I carry on?")

        self._close_dangling_tool_calls()
        return "".join(reply_parts).strip()

    def _stream_turn(self, model: str, reply_parts: list[str]) -> Any:
        with self.client.beta.messages.stream(**self._params(model)) as stream:
            for event in stream:
                if event.type == "text":
                    reply_parts.append(event.text)
                    self.callbacks.on_text(event.text)
            return stream.get_final_message()

    # ------------------------------------------------------------ tools

    def _escalate(self, block: Any, model: str) -> tuple[dict[str, Any], str]:
        args = block.input if isinstance(block.input, dict) else {}
        reason = str(args.get("reason", ""))[:200]
        if model == self.cfg.smart_model:
            text = "You are already the expert mind. Complete the request yourself."
        elif self.mode != "auto":
            text = "The expert model is switched off (fast mode). Do your best with the request yourself."
        else:
            model = self.cfg.smart_model
            text = ("Handed over. You are now the expert mind: complete the user's request fully yourself "
                    "and don't escalate again.")
            audit("escalate", reason=reason, to=model)
            self.callbacks.on_escalate(model, reason)
        return {"type": "tool_result", "tool_use_id": block.id, "content": text}, model

    def _run_tool(self, block: Any) -> dict[str, Any]:
        name, args = block.name, block.input

        def result(content: str, ok: bool) -> dict[str, Any]:
            self.callbacks.on_tool_end(name, content, ok)
            r: dict[str, Any] = {"type": "tool_result", "tool_use_id": block.id, "content": content[:MAX_RESULT_CHARS]}
            if not ok:
                r["is_error"] = True
            return r

        t = self._by_name.get(name)
        if t is None:
            return result(f"Unknown tool '{name}'.", False)
        err = validate_args(t, args)
        if err:
            audit("tool_invalid", tool=name, args=args, error=err)
            return result(f"Invalid input: {err}", False)

        allowed, reason = self.gate.check(t, args)
        audit("tool_permission", tool=name, args=args, tier=t.tier_for(args).value, allowed=allowed, reason=reason)
        if not allowed:
            return result(reason, False)

        self.callbacks.on_tool_start(name, args)
        try:
            output = str(t.func(**args))
            ok = True
        except Exception as e:  # report tool failures to Claude instead of crashing
            log.exception("tool %s failed", name)
            output, ok = f"Error: {type(e).__name__}: {e}", False
        audit("tool_run", tool=name, args=args, ok=ok, result=output[:500])
        return result(output, ok)

    # ------------------------------------------------------------ history hygiene

    def _close_dangling_tool_calls(self) -> None:
        """If the last assistant turn called tools that never got results (Ctrl+C, a cut-off
        reply), add 'cancelled' results so the conversation stays valid for the next request."""
        if not self.messages or self.messages[-1]["role"] != "assistant":
            return
        content = self.messages[-1]["content"]
        pending = [b for b in content if getattr(b, "type", None) == "tool_use"] if isinstance(content, list) else []
        if pending:
            self.messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b.id, "content": "Cancelled: this action was not run.",
                 "is_error": True} for b in pending]})

    def _check_length(self, response: Any) -> None:
        usage = getattr(response, "usage", None)
        total = sum((getattr(usage, k, 0) or 0) for k in
                    ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) if usage else 0
        if total > MAX_HISTORY_INPUT_TOKENS:
            self._pending_reset = True

    def end_of_request_housekeeping(self) -> bool:
        """Call after ask(). Starts a fresh conversation if this one has grown too long."""
        if self._pending_reset:
            self._pending_reset = False
            self.reset()
            return True
        return False
