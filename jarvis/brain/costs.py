"""Cost meter: estimates what each request costs from the token usage the API reports.

These are list-price estimates. The Usage page at console.anthropic.com is the source of truth.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from jarvis.config import DATA_DIR

USAGE_FILE = DATA_DIR / "usage.json"

# USD per million tokens: (input, output, cache write 5-min, cache read)
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}
# Haiku 5.5 charges a higher rate when a single prompt is over 100K tokens.
HAIKU_LONG_PROMPT = (0.50, 2.50, 0.625, 0.05)
WEB_SEARCH_USD = 10.00 / 1000

NAMES = {"claude-opus-5-5": "Opus 5.5", "claude-sonnet-5-5": "Sonnet 5.5", "claude-haiku-5-5": "Haiku 5.5"}


def display_name(model: str) -> str:
    if model.startswith("local:"):
        return "Local " + model.split(":", 1)[1]
    return NAMES.get(model, model)


def _n(usage: Any, attr: str) -> int:
    return int(getattr(usage, attr, 0) or 0)


def call_cost(model: str, usage: Any) -> float | None:
    """Cost in USD of one API call, or None if the model's price isn't known."""
    if model.startswith("local:"):
        return 0.0  # runs on this laptop: free
    if usage is None or model not in PRICES:
        return None
    fresh, written, read = _n(usage, "input_tokens"), _n(usage, "cache_creation_input_tokens"), _n(usage, "cache_read_input_tokens")
    p_in, p_out, p_write, p_read = PRICES[model]
    if model == "claude-haiku-5-5" and fresh + written + read > 100_000:
        p_in, p_out, p_write, p_read = HAIKU_LONG_PROMPT
    cost = (fresh * p_in + written * p_write + read * p_read + _n(usage, "output_tokens") * p_out) / 1_000_000
    searches = _n(getattr(usage, "server_tool_use", None), "web_search_requests")
    return cost + searches * WEB_SEARCH_USD


@dataclass
class RequestStats:
    """Everything one user request cost, across all its API calls."""
    models: list[str] = field(default_factory=list)   # in order used, without repeats
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    unpriced_calls: int = 0
    by_model: dict[str, float] = field(default_factory=dict)

    def add(self, model: str, usage: Any) -> None:
        if model not in self.models:
            self.models.append(model)
        self.calls += 1
        self.input_tokens += sum(_n(usage, a) for a in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        self.output_tokens += _n(usage, "output_tokens")
        c = call_cost(model, usage)
        if c is None:
            self.unpriced_calls += 1
        else:
            self.cost += c
            self.by_model[model] = self.by_model.get(model, 0.0) + c


class CostLedger:
    """Running totals for this session and for all time (saved in data/usage.json)."""

    def __init__(self) -> None:
        self.session_cost = 0.0
        self.session_requests = 0
        self.session_by_model: dict[str, float] = {}
        self.all_time = self._load()

    @staticmethod
    def _load() -> dict[str, Any]:
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {"total_usd": float(data.get("total_usd", 0.0)), "requests": int(data.get("requests", 0)),
                        "by_model": dict(data.get("by_model", {}))}
        except (OSError, ValueError):
            pass
        return {"total_usd": 0.0, "requests": 0, "by_model": {}}

    def record(self, stats: RequestStats) -> None:
        self.session_cost += stats.cost
        self.session_requests += 1
        self.all_time["total_usd"] += stats.cost
        self.all_time["requests"] += 1
        for model, c in stats.by_model.items():
            self.session_by_model[model] = self.session_by_model.get(model, 0.0) + c
            self.all_time["by_model"][model] = self.all_time["by_model"].get(model, 0.0) + c
        try:
            USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            USAGE_FILE.write_text(json.dumps(self.all_time, indent=2), encoding="utf-8")
        except OSError:
            pass


def fmt_usd(x: float) -> str:
    return f"${x:.4f}" if x < 0.01 else f"${x:.3f}" if x < 1 else f"${x:.2f}"
