"""Terminal interface: type to JARVIS, it streams replies and acts on the PC.

Run with:  python -m jarvis
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import threading
import time
import warnings

import anthropic
from rich.console import Console
from rich.panel import Panel

from jarvis import __version__
from jarvis.brain.agent import Agent, Callbacks
from jarvis.brain.costs import CostLedger, RequestStats, display_name, fmt_usd
from jarvis.brain.permissions import PermissionGate, pin_is_set, set_pin
from jarvis.config import EFFORTS, MODES, Config, load_config
from jarvis.events import bus
from jarvis.log import audit, setup_logging
from jarvis.tools import load_tools

if sys.stdout is None or "--background" in sys.argv:  # pythonw (background): no console to print to
    from jarvis.service import redirect_output
    redirect_output()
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


def _banner(cfg: Config, voice: bool = False) -> None:
    hint = f"Say 'Hey {cfg.assistant_name}' to talk." if voice else "Type a request, or /help."
    console.print(Panel.fit(
        f"[bold cyan]J.A.R.V.I.S.[/]  [dim]v{__version__}[/]\n"
        f"[dim]Brain:[/] {_mode_text(cfg, cfg.mode)}\n"
        f"[dim]{hint}[/]",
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
    left = max(0.0, cfg.credit_usd - ledger.all_time["total_usd"]) if cfg.credit_usd > 0 else None
    bus.emit("meter", route=route, tokens=tokens, cost="≈" + cost, session=fmt_usd(ledger.session_cost),
             left=fmt_usd(left) if left is not None else "")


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


GOOGLE_STEPS = """[bold]One-time Google setup (about 5 minutes):[/]
  1. Open https://console.cloud.google.com and create a project (any name, e.g. "jarvis").
  2. APIs & Services > Library: enable [bold]Gmail API[/], [bold]Google Calendar API[/] and [bold]People API[/].
  3. APIs & Services > OAuth consent screen: User type External, fill in the app name, and add your own
     Gmail address under Test users.
  4. APIs & Services > Credentials > Create credentials > OAuth client ID > Application type [bold]Desktop app[/].
     Download the JSON and save it as  E:\\JARVIS\\data\\google\\credentials.json
  5. Run again:  .venv\\Scripts\\python -m jarvis --google-login"""

SLOW_TOOLS = {  # tools worth a spoken "working on it" (tool name -> what the HUD shows)
    "start_project": "Setting up the project", "check_project": "Running checks",
    "run_command": "Running command", "watch_project": "Starting the watcher",
}


def _progress_kind(reason: str) -> tuple[str, str]:
    """Which 'working on it' line fits why the request went to the expert model."""
    r = reason.lower()
    if any(w in r for w in ("plan", "project", "design", "schedule", "roadmap")):
        return "plan", "Drafting the plan"
    if any(w in r for w in ("code", "debug", "bug", "error", "fix", "program", "script")):
        return "code", "Working on the code"
    if any(w in r for w in ("write", "essay", "email", "draft", "letter", "summar")):
        return "write", "Drafting"
    return "think", "Thinking it through"


def _level_emitter():
    """Mic level -> HUD, at most ~12 times a second."""
    last = [0.0]

    def emit(level: float) -> None:
        now = time.monotonic()
        if now - last[0] >= 0.08:
            last[0] = now
            bus.emit("level", value=round(level, 4))
    return emit


def _ask_safely(agent: Agent, text: str) -> str | None:
    """Run one request. Returns a short error message for the user, or None if it went fine."""
    audit("user_request", text=text)
    bus.emit("brain", model=display_name(agent.starting_model()))
    try:
        agent.ask(text)
        return None
    except anthropic.AuthenticationError:
        msg = "The API key was rejected. Check ANTHROPIC_API_KEY in .env."
    except anthropic.RateLimitError:
        msg = "I'm being rate limited by the API. Give me a moment and try again."
    except anthropic.APIConnectionError:
        msg = "I can't reach the Claude API. Please check the internet connection."
    except anthropic.APIStatusError as e:
        msg = e.message
        if "credit balance" in msg.lower():
            msg = "Your API credit has run out. Top up at console.anthropic.com, under Billing."
        else:
            msg = f"API error {e.status_code}: {msg}"
    console.print(f"\n[red]{msg}[/]")
    bus.emit("notice", text=msg)
    return msg


def _after_request(cfg: Config, agent: Agent, ledger: CostLedger) -> None:
    if agent.last_stats.calls:
        ledger.record(agent.last_stats)
        audit("request_cost", usd=round(agent.last_stats.cost, 6), models=agent.last_stats.models)
        _meter(cfg, agent.last_stats, ledger)
    if agent.end_of_request_housekeeping():
        console.print("[dim](Conversation was getting long, so I've started a fresh one.)[/]")


def run() -> None:
    parser = argparse.ArgumentParser(prog="jarvis", description="J.A.R.V.I.S. personal assistant")
    parser.add_argument("--voice", action="store_true", help="talk to JARVIS: say 'Hey JARVIS' to wake it")
    parser.add_argument("--mic-test", action="store_true", help="check the microphone, wake word, clap and voice ID")
    parser.add_argument("--enroll", metavar="NAME", help="teach JARVIS a voice (the first one enrolled is the owner)")
    parser.add_argument("--role", choices=["owner", "trusted", "guest"], help="role for --enroll (default: trusted)")
    parser.add_argument("--voices", action="store_true", help="list enrolled voices")
    parser.add_argument("--forget", metavar="NAME", help="remove an enrolled voice")
    parser.add_argument("--hud", action="store_true", help="show the sci-fi HUD in typed mode too")
    parser.add_argument("--no-hud", action="store_true", help="don't show the HUD")
    parser.add_argument("--set-pin", action="store_true", help="set the PIN used for high-risk actions")
    parser.add_argument("--background", action="store_true", help="run hidden (tray icon), wake on your call")
    parser.add_argument("--install", action="store_true", help="start JARVIS with Windows, in the background")
    parser.add_argument("--uninstall", action="store_true", help="stop starting JARVIS with Windows")
    parser.add_argument("--google-login", action="store_true", help="connect Gmail, Calendar and Contacts")
    args = parser.parse_args()
    if args.background:
        args.voice = True

    if sys.platform == "win32" and not args.background:
        os.system("")  # enable ANSI colours in older consoles

    setup_logging()
    cfg = load_config()

    if args.google_login:
        from jarvis.comms import google
        try:
            console.print("A browser window will open: sign in with your Google account and allow access.")
            console.print(f"[green]Connected to {google.login()}.[/] Gmail, Calendar and Contacts are ready.")
        except google.GoogleNotConnected as e:
            console.print(f"[yellow]{e}[/]\n{GOOGLE_STEPS}")
        return

    if args.install or args.uninstall:
        from jarvis import service
        if args.install:
            path = service.install()
            console.print(f"[green]Done.[/] JARVIS now starts with Windows in the background ({path}),\n"
                          "and it's starting now. Look for the reactor icon by the clock. Say 'Hey JARVIS' any time.")
        else:
            console.print("Removed from startup." if service.uninstall() else "JARVIS wasn't set to start with Windows.")
        return

    if args.voice:
        from jarvis import service
        if not service.claim_single_instance():  # already running: wake that one instead
            woke = service.wake_running_instance(int(cfg.hud["port"]))
            console.print("JARVIS is already running" + (", so I've woken it." if woke else "."))
            return

    if args.set_pin:
        _set_pin_flow()
        return

    if args.enroll or args.voices or args.forget:
        from jarvis.voice import enroll
        if args.enroll:
            enroll.enroll(cfg, console, args.enroll.strip(), args.role)
        elif args.forget:
            enroll.forget(console, args.forget.strip())
        else:
            enroll.list_voices(console)
        return

    if args.mic_test:
        from jarvis.voice.session import Voice, mic_test
        mic_test(console, Voice(cfg, console))
        return

    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No Anthropic API key found.[/] Copy [bold].env.example[/] to [bold].env[/] "
                      "and paste your key from https://console.anthropic.com")
        return

    tools = load_tools(cfg)
    voice = None
    if args.voice:
        from jarvis.voice.session import Voice  # heavy imports only when talking
        voice = Voice(cfg, console)
    gate = PermissionGate(confirm=voice.confirm if voice else _confirm, ask_pin=_ask_pin)
    ledger = CostLedger()
    state = {"streaming": False}

    def on_text(text: str) -> None:
        state["active"] = time.monotonic()
        if not state["streaming"]:
            console.print(f"\n[bold cyan]{cfg.assistant_name}[/] ", end="")
            state["streaming"] = True
            if not state.get("replied"):
                state["replied"] = True
                bus.emit("reply_start")
                bus.emit("state", value="speaking")
        console.print(text, end="", markup=False)
        bus.emit("reply", text=text)
        if voice:
            voice.speaker.feed(text)

    def on_tool_start(name: str, tool_args: dict) -> None:
        state["streaming"] = False
        state["active"] = time.monotonic()
        shown = ", ".join(f"{k}={v!r}" for k, v in tool_args.items())
        console.print(f"\n[dim]  ⚙ {name}({shown})[/]", end="")
        bus.emit("tool", name=name, args=tool_args)
        if voice and name in SLOW_TOOLS:
            voice.progress(name, SLOW_TOOLS[name])

    def on_tool_end(name: str, result: str, ok: bool) -> None:
        if not ok:
            console.print(f"\n[dim red]  ✗ {result.splitlines()[0][:150] if result else ''}[/]", end="")
        bus.emit("tool_end", name=name, ok=ok, result=result[:300])

    def on_notice(msg: str) -> None:
        state["streaming"] = False
        console.print(f"\n[yellow]{msg}[/]", end="")
        bus.emit("notice", text=msg)
        if voice:
            voice.speaker.flush()
            voice.speaker.feed(msg + "\n")

    def on_escalate(model: str, reason: str) -> None:
        state["streaming"] = False
        console.print(f"\n[dim magenta]  ↗ handing to {display_name(model)}{f' ({reason})' if reason else ''}[/]", end="")
        bus.emit("escalate", model=display_name(model), reason=reason)
        if voice:  # tell the user what's happening instead of going quiet while the expert thinks
            kind, hud_text = _progress_kind(reason)
            voice.progress(kind, f"{display_name(model)} · {hud_text}")

    agent = Agent(cfg=cfg, tools=tools, gate=gate,
                  callbacks=Callbacks(on_text, on_tool_start, on_tool_end, on_notice, on_escalate))

    # The HUD (Phase 4): on by default when talking, on request when typing.
    hud = None
    if cfg.hud["enabled"] and not args.no_hud and (voice or args.hud):
        from jarvis.hud.controller import HudController
        from jarvis.voice.voiceid import load_profiles
        owner = next((n for n, p in load_profiles().items() if p["role"] == "owner"), "")
        hud = HudController(cfg, on_activate=(lambda: voice.trigger("hud")) if voice else None,
                            background=args.background, user=owner, voice=bool(voice))
        try:
            hud.start()
            console.print(f"[dim]HUD: {hud.server.url}  (press T in it to switch theme)[/]")
        except OSError as e:
            console.print(f"[yellow]HUD couldn't start ({e}). Is another JARVIS already running?[/]")
            hud = None

    tray = None
    if voice:  # tray icon: wake, pause listening, quit
        import _thread
        from jarvis.service import Tray

        def set_paused(p: bool) -> None:
            voice.muted = p
            bus.emit("notice", text="Listening paused" if p else "Listening resumed")
        def quit_jarvis() -> None:
            voice.quitting = True
            _thread.interrupt_main()
        tray = Tray(on_wake=lambda: voice.trigger("tray"), on_quit=quit_jarvis, on_pause=set_paused)
        try:
            tray.start()
        except Exception as e:
            console.print(f"[yellow]No tray icon ({e}).[/]")
            tray = None
    # Error-watcher alerts: spoken in voice mode, printed when typing.
    from jarvis.dev import watcher

    def typed_alert(a: dict) -> None:
        bus.emit("alert", title=a["title"], text=a["text"])
        console.print(f"\n[bold yellow]⚠ {a['title']}[/]\n[yellow]{a['text']}[/]\n[dim]Ask me to fix it.[/]")
    watcher.ALERT_SINK = voice.alerts.put if voice else typed_alert

    # DevOps guardian (Phase 6): watches Vercel, sites and CI in the background.
    from jarvis.devops import sentinel as sentinel_mod
    d = cfg.devops
    if d["enabled"]:
        sentinel_mod.SENTINEL = sentinel_mod.Sentinel(
            sentinel_mod.SentinelConfig(sites=list(d["sites"] or []), github_repos=list(d["github_repos"] or []),
                                        poll_seconds=int(d["poll_seconds"])),
            alert=lambda a: (voice.alerts.put(a) if voice else typed_alert(a)))
        if sentinel_mod.SENTINEL.active:
            sentinel_mod.SENTINEL.start()
            what = [n for n, on in (("Vercel", sentinel_mod.SENTINEL.vercel), ("sites", d["sites"]),
                                    ("CI", d["github_repos"])) if on]
            console.print(f"[dim]DevOps guardian watching: {', '.join(what)}.[/]")

    if voice:
        voice.mic.on_level = _level_emitter()
        if cfg.hud["hotkey"]:
            from jarvis.voice import hotkey
            if hotkey.start(cfg.hud["hotkey"], lambda: voice.trigger("hotkey")):
                console.print(f"[dim]Hotkey: {cfg.hud['hotkey'].upper()} wakes JARVIS from any app.[/]")
            else:
                console.print(f"[yellow]Couldn't register the hotkey {cfg.hud['hotkey']} (another app uses it).[/]")

    _banner(cfg, voice=bool(voice))
    if not pin_is_set():
        console.print("[dim]Tip: run `python -m jarvis --set-pin` to enable high-risk actions that need a PIN.[/]")
    audit("session_start", mode=cfg.mode, fast=cfg.fast_model, smart=cfg.smart_model, voice=bool(voice))

    if voice:
        from jarvis.voice.session import run_voice
        console.print(f"[dim]Voice: Whisper {voice.stt.name} on {voice.stt.device.upper()}, "
                      f"speaking as {cfg.voice['tts_voice']}.[/]")

        def ask(text: str) -> str | None:
            state["streaming"], state["replied"] = False, False
            state["active"] = time.monotonic()
            done = threading.Event()

            def still_working() -> None:  # long silence while busy: say so, at most twice
                said = 0
                while not done.wait(1.0) and said < 2:
                    if time.monotonic() - state["active"] > 14 and not voice.speaker.speaking:
                        voice.progress("still")
                        state["active"] = time.monotonic()
                        said += 1
            threading.Thread(target=still_working, daemon=True).start()
            try:
                return _ask_safely(agent, text)
            finally:
                done.set()
                bus.emit("reply_end")

        if args.background and tray:
            tray.notify("J.A.R.V.I.S. is running", f"Say 'Hey {cfg.assistant_name}', clap twice or press "
                                                    f"{cfg.hud['hotkey'].upper()}.")
        try:
            run_voice(cfg, console, voice, gate, ask, lambda: _after_request(cfg, agent, ledger),
                      announce=not args.background)
        finally:
            if hud:
                hud.window.close()
            if tray:
                tray.stop()
        return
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
                gate.forget_approvals()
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

        state["streaming"], state["replied"] = False, False
        bus.emit("user", text=text, who="YOU")
        bus.emit("state", value="thinking")
        try:
            _ask_safely(agent, text)
        except KeyboardInterrupt:
            console.print("\n[yellow]Cancelled.[/]")
        console.print()
        _after_request(cfg, agent, ledger)
        bus.emit("state", value="standby")


if __name__ == "__main__":
    run()
