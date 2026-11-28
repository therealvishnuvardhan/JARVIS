"""Terminal interface: type to JARVIS, it streams replies and acts on the PC.

Run with:  python -m jarvis
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import warnings

import anthropic
from rich.console import Console
from rich.panel import Panel

from jarvis import __version__
from jarvis.brain.agent import Agent, Callbacks
from jarvis.brain.costs import CostLedger, RequestStats, display_name, fmt_usd
from jarvis.brain.permissions import PermissionGate, pin_is_set, set_pin
from jarvis.config import EFFORTS, MODES, Config, load_config
from jarvis.log import audit, setup_logging
from jarvis.tools import load_tools

for _stream in (sys.stdout, sys.stderr):  # symbols like ⚡ ≈ → must not crash older Windows consoles
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

console = Console(highlight=False)
warnings.filterwarnings("ignore", category=SyntaxWarning)  # noisy third-party (wmi) warnings

HELP = """[bold]Commands[/]
  /help            show this help
  /tools           list what JARVIS can do and each action's permission level
  /mode MODE       auto (hybrid) | fast (always fast model) | smart (always expert model)
  /effort LEVEL    low | medium | high: how hard the expert model thinks
  /cost            spending for this session and all time
  /reset           start a fresh conversation
  /exit            quit (or Ctrl+D)
Press Ctrl+C while JARVIS is working to cancel the current request."""

MODE_TEXT = {"auto": "hybrid: {fast} first, {smart} for hard requests",
             "fast": "fast only: {fast}", "smart": "expert only: {smart}"}


def _confirm(action: str) -> bool:
    console.print()
    answer = console.input(f"[bold yellow]  ⚠  Permission needed:[/] {action}. Proceed? [bold](y/n)[/] ")
    return answer.strip().lower() in ("y", "yes")


def _ask_pin() -> str:
    return getpass.getpass("  PIN: ")


def _mode_text(cfg: Config, mode: str) -> str:
    return MODE_TEXT[mode].format(fast=display_name(cfg.fast_model), smart=display_name(cfg.smart_model))


def _banner(cfg: Config) -> None:
    console.print(Panel.fit(
        f"[bold cyan]J.A.R.V.I.S.[/]  [dim]v{__version__}[/]\n"
        f"[dim]Brain:[/] {_mode_text(cfg, cfg.mode)}\n"
        f"[dim]Type a request, or /help.[/]",
        border_style="cyan"))


def _set_pin_flow() -> None:
    pin = getpass.getpass("New PIN (4+ digits): ")
    if len(pin) < 4 or pin != getpass.getpass("Repeat PIN: "):
        console.print("[red]PINs didn't match or were too short. Nothing changed.[/]")
        return
    set_pin(pin)
    console.print("[green]PIN saved.[/] JARVIS will ask for it before high-risk actions.")


def _credit_left(cfg: Config, ledger: CostLedger) -> str:
    if cfg.credit_usd <= 0:
        return ""
    left = max(0.0, cfg.credit_usd - ledger.all_time["total_usd"])
    return f" · ≈{fmt_usd(left)} of {fmt_usd(cfg.credit_usd)} left"


def _meter(cfg: Config, stats: RequestStats, ledger: CostLedger) -> None:
    if not stats.calls:
        return
    route = " → ".join(display_name(m) for m in stats.models)
    tokens = f"{stats.input_tokens / 1000:.1f}K in / {stats.output_tokens / 1000:.1f}K out"
    cost = fmt_usd(stats.cost) + ("+?" if stats.unpriced_calls else "")
    console.print(f"[dim]  ⚡ {route} · {tokens} · ≈{cost} · session {fmt_usd(ledger.session_cost)}"
                  f"{_credit_left(cfg, ledger)}[/]")


def _cost_report(cfg: Config, ledger: CostLedger) -> None:
    console.print(f"[bold]This session:[/] {fmt_usd(ledger.session_cost)} over {ledger.session_requests} requests")
    for m, c in sorted(ledger.session_by_model.items(), key=lambda x: -x[1]):
        console.print(f"   {display_name(m):<12} {fmt_usd(c)}")
    at = ledger.all_time
    console.print(f"[bold]All time:[/] {fmt_usd(at['total_usd'])} over {at['requests']} requests"
                  f"{_credit_left(cfg, ledger)}")
    for m, c in sorted(at["by_model"].items(), key=lambda x: -x[1]):
        console.print(f"   {display_name(m):<12} {fmt_usd(c)}")
    console.print("[dim]Estimates at list prices. The exact figure is on the Usage page at console.anthropic.com.[/]")


def run() -> None:
    parser = argparse.ArgumentParser(prog="jarvis", description="J.A.R.V.I.S. personal assistant")
    parser.add_argument("--set-pin", action="store_true", help="set the PIN used for high-risk actions")
    args = parser.parse_args()

    if sys.platform == "win32":
        os.system("")  # enable ANSI colours in older consoles

    setup_logging()
    cfg = load_config()

    if args.set_pin:
        _set_pin_flow()
        return

    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No Anthropic API key found.[/] Copy [bold].env.example[/] to [bold].env[/] "
                      "and paste your key from https://console.anthropic.com")
        return

    tools = load_tools(cfg)
    gate = PermissionGate(confirm=_confirm, ask_pin=_ask_pin)
    ledger = CostLedger()
    state = {"streaming": False}

    def on_text(text: str) -> None:
        if not state["streaming"]:
            console.print(f"\n[bold cyan]{cfg.assistant_name}[/] ", end="")
            state["streaming"] = True
        console.print(text, end="", markup=False)

    def on_tool_start(name: str, tool_args: dict) -> None:
        state["streaming"] = False
        shown = ", ".join(f"{k}={v!r}" for k, v in tool_args.items())
        console.print(f"\n[dim]  ⚙ {name}({shown})[/]", end="")

    def on_tool_end(name: str, result: str, ok: bool) -> None:
        if not ok:
            console.print(f"\n[dim red]  ✗ {result.splitlines()[0][:150]}[/]", end="")

    def on_notice(msg: str) -> None:
        state["streaming"] = False
        console.print(f"\n[yellow]{msg}[/]", end="")

    def on_escalate(model: str, reason: str) -> None:
        state["streaming"] = False
        console.print(f"\n[dim magenta]  ↗ handing to {display_name(model)}{f' ({reason})' if reason else ''}[/]", end="")

    agent = Agent(cfg=cfg, tools=tools, gate=gate,
                  callbacks=Callbacks(on_text, on_tool_start, on_tool_end, on_notice, on_escalate))

    _banner(cfg)
    if not pin_is_set():
        console.print("[dim]Tip: run `python -m jarvis --set-pin` to enable high-risk actions that need a PIN.[/]")
    audit("session_start", mode=cfg.mode, fast=cfg.fast_model, smart=cfg.smart_model)
    console.print(f"[bold cyan]{cfg.assistant_name}[/] Systems online. How can I help, {cfg.user_title}?")

    while True:
        try:
            text = console.input("\n[bold green]You ›[/] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print(f"\n[bold cyan]{cfg.assistant_name}[/] Goodbye, {cfg.user_title}.")
            break
        if not text:
            continue

        if text.startswith("/"):
            cmd, _, arg = text.partition(" ")
            arg = arg.strip().lower()
            if cmd in ("/exit", "/quit"):
                console.print(f"[bold cyan]{cfg.assistant_name}[/] Goodbye, {cfg.user_title}.")
                break
            if cmd == "/help":
                console.print(HELP)
            elif cmd == "/reset":
                agent.reset()
                console.print("[dim]Conversation cleared.[/]")
            elif cmd == "/tools":
                for t in tools:
                    tier = t.tier.value if not callable(t.tier) else "depends"
                    console.print(f"  [cyan]{t.name:<18}[/] [dim]{tier:<8}[/] {t.description[:90]}")
                if cfg.web_search:
                    console.print(f"  [cyan]{'web_search':<18}[/] [dim]{'safe':<8}[/] Search the web (runs on Anthropic's servers)")
            elif cmd == "/mode" and arg in MODES:
                agent.mode = arg
                console.print(f"[dim]Mode: {_mode_text(cfg, arg)}.[/]")
            elif cmd == "/effort" and arg in EFFORTS:
                cfg.smart_effort = arg
                console.print(f"[dim]{display_name(cfg.smart_model)} will think at '{arg}' effort.[/]")
            elif cmd == "/cost":
                _cost_report(cfg, ledger)
            else:
                console.print("[dim]Unknown command. Type /help.[/]")
            continue

        state["streaming"] = False
        audit("user_request", text=text)
        try:
            agent.ask(text)
        except KeyboardInterrupt:
            console.print("\n[yellow]Cancelled.[/]")
        except anthropic.AuthenticationError:
            console.print("\n[red]The API key was rejected. Check ANTHROPIC_API_KEY in .env.[/]")
        except anthropic.RateLimitError:
            console.print("\n[red]Rate limited by the API. Wait a moment and try again.[/]")
        except anthropic.APIConnectionError:
            console.print("\n[red]Can't reach the Claude API. Check your internet connection.[/]")
        except anthropic.APIStatusError as e:
            msg = e.message
            if "credit balance" in msg.lower():
                msg = "Your API credit has run out. Top up at console.anthropic.com (Billing)."
            console.print(f"\n[red]API error {e.status_code}: {msg}[/]")
        console.print()
        if agent.last_stats.calls:
            ledger.record(agent.last_stats)
            audit("request_cost", usd=round(agent.last_stats.cost, 6), models=agent.last_stats.models)
            _meter(cfg, agent.last_stats, ledger)
        if agent.end_of_request_housekeeping():
            console.print("[dim](Conversation was getting long, so I've started a fresh one.)[/]")


if __name__ == "__main__":
    run()
