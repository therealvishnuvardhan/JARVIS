"""JARVIS changes its own settings and HUD layout when asked ("call me boss", "move the calendar down",
"use the gold theme"). Changes are saved to config.yaml / data/hud_layout.json and applied right away
where possible, so nobody has to edit files by hand."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Literal

from jarvis.config import DATA_DIR, ROOT
from jarvis.events import bus
from jarvis.tools.registry import tool

CONFIG_FILE = ROOT / "config.yaml"
LAYOUT_FILE = DATA_DIR / "hud_layout.json"
CFG = None                                   # the live Config, set by load_tools
ON_CHANGE: Callable[[str, Any], None] = lambda key, value: None   # main.py hooks live updates in

# friendly name -> (yaml section, key, type, needs restart)
SETTINGS: dict[str, tuple[str, str, type, bool]] = {
    "my_name": ("assistant", "user_name", str, False),
    "what_to_call_me": ("assistant", "user_title", str, False),
    "voice": ("voice", "kokoro_voice", str, False),
    "speech_speed": ("voice", "kokoro_speed", float, False),
    "voice_effect": ("voice", "tts_effect", bool, False),
    "wake_sensitivity": ("voice", "wake_threshold", float, True),
    "mic_boost": ("voice", "mic_gain", float, True),
    "follow_up_seconds": ("voice", "follow_up_seconds", float, False),
    "clap_to_wake": ("voice", "clap_wake", bool, True),
    "gesture_wake": ("voice", "gestures", bool, False),
    "interrupt_by_talking": ("voice", "barge_in", bool, False),
    "voice_match_strictness": ("voice", "voice_id_threshold", float, False),
    "voice_match_margin": ("voice", "voice_id_margin", float, False),
    "hud_theme": ("hud", "theme", str, False),
    "hide_hud_when_idle": ("hud", "hide_when_idle", bool, False),
    "focus_mode": ("hud", "focus_mode", bool, False),
    "weather_city": ("hud", "weather_city", str, True),
    "brain_mode": ("brain", "mode", str, False),
    "thinking_effort": ("brain", "smart_effort", str, False),
    "local_model": ("brain", "local_model", str, False),
    "projects_folder": ("dev", "projects_root", str, False),
    "code_editor": ("dev", "editor", str, False),
    "morning_briefing": ("assistant", "morning_briefing", bool, False),
    "hud_fullscreen": ("hud", "fullscreen", bool, True),
    "camera": ("hud", "camera", str, False),   # auto (prefers a plugged-in USB webcam) or a number from list_cameras
    "hud_steps_aside_for_apps": ("hud", "step_aside", bool, False),
    "wake_hotkey": ("hud", "hotkey", str, True),
    "fast_model": ("brain", "fast_model", str, False),
    "expert_model": ("brain", "smart_model", str, False),
    "fast_effort": ("brain", "fast_effort", str, False),
    "web_search": ("brain", "web_search", bool, True),
    "max_tool_steps": ("brain", "max_tool_steps", float, False),
    "listening_timeout": ("voice", "end_silence", float, False),
    "clap_sensitivity": ("voice", "clap_sensitivity", float, True),
    "voice_id": ("voice", "voice_id", bool, True),
    "strangers": ("voice", "strangers", str, False),
    "credit_usd": ("billing", "credit_usd", float, False),
    "whatsapp_remote": ("assistant", "whatsapp_remote", bool, True),
}

# Sections JARVIS may edit with set_config_value. Secrets live in .env, which is never touched.
EDITABLE_SECTIONS = {"assistant", "brain", "voice", "hud", "dev", "devops", "comms", "billing", "apps",
                     "search_roots", "protocols", "home", "food", "ghost"}

PANELS = {
    "cpu": "CPU", "processes": "top processes", "gpu": "GPU", "memory": "memory & power", "storage": "storage",
    "network": "network traffic", "clock": "clock & calendar", "weather": "weather", "schedule": "schedule",
    "activity": "activity log", "neural": "neural core (model & cost)", "deployments": "deployments",
    "ticker": "news ticker", "gauges": "gauges around the reactor", "topbar": "top status bar",
}
DEFAULT_LAYOUT = {"left": ["cpu", "processes", "gpu", "memory", "storage", "network"],
                  "right": ["clock", "weather", "schedule", "activity"], "hidden": []}


# ---------------------------------------------------------------- config.yaml editing (keeps comments)

def _yaml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    return json.dumps(s) if (not s or re.search(r"[:#,\[\]{}&*!|>'\"%@`]", s) or s.strip() != s) else s


def write_config_value(section: str, key: str, value: Any) -> None:
    """Change one value in config.yaml in place, keeping every comment and the layout."""
    lines = CONFIG_FILE.read_text(encoding="utf-8-sig").splitlines()
    in_section, done = False, False
    for i, line in enumerate(lines):
        if re.match(rf"^{re.escape(section)}:\s*(#.*)?$", line):
            in_section = True
            continue
        if in_section and re.match(r"^\S", line):        # next top-level section
            lines.insert(i, f"  {key}: {_yaml_value(value)}")
            done = True
            break
        m = re.match(rf"^(\s+{re.escape(key)}:\s*)([^#]*?)(\s*#.*)?$", line) if in_section else None
        if m:
            lines[i] = f"{m.group(1)}{_yaml_value(value)}{(' ' + m.group(3).strip()) if m.group(3) else ''}"
            done = True
            break
    if not done:
        if not in_section:
            lines += ["", f"{section}:"]
        lines.append(f"  {key}: {_yaml_value(value)}")
    CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _apply_live(section: str, key: str, value: Any) -> None:
    if CFG is None:
        return
    if section == "assistant" and key in ("user_name", "user_title", "morning_briefing"):
        setattr(CFG, key, value)
    elif section == "brain" or section == "assistant":
        attr = {"mode": "mode", "smart_effort": "smart_effort", "local_model": "local_model",
                "fast_model": "fast_model", "smart_model": "smart_model", "fast_effort": "fast_effort",
                "web_search": "web_search", "max_tool_steps": "max_tool_steps",
                "whatsapp_remote": "whatsapp_remote"}.get(key)
        if attr and hasattr(CFG, attr):
            setattr(CFG, attr, int(value) if attr == "max_tool_steps" else value)
    elif isinstance(getattr(CFG, section, None), dict):
        getattr(CFG, section)[key] = value


@tool()
def change_setting(setting: Literal[tuple(SETTINGS)], value: str) -> str:  # type: ignore[valid-type]
    """Change one of JARVIS's own settings when the user asks (e.g. "call me boss" -> what_to_call_me="boss";
    "my name is Vish" -> my_name; "speak a bit slower" -> speech_speed="0.9"; "use the gold theme" ->
    hud_theme="hologram"; "change the weather to Bangalore" -> weather_city="Bengaluru, IN"). Saved permanently.

    Args:
        setting: Which setting.
        value: The new value. Voices: bm_george, bm_lewis, bm_daniel, bm_fable or a blend like
            "bm_george:0.7,bm_lewis:0.3". Themes: reactor, hologram. Brain modes: auto, fast, smart, local.
    """
    section, key, typ, restart = SETTINGS[setting]
    try:
        if typ is bool:
            v: Any = str(value).strip().lower() in ("1", "true", "yes", "on", "enable", "enabled")
        elif typ is float:
            v = float(value)
        else:
            v = str(value).strip()
    except ValueError:
        return f"'{value}' isn't a valid value for {setting}."
    write_config_value(section, key, v)
    _apply_live(section, key, v)
    ON_CHANGE(setting, v)
    return f"Saved: {setting} = {v}." + (" Takes effect after a restart (tray icon > Quit, then start JARVIS)." if restart else "")


@tool()
def view_settings(section: str = "") -> str:
    """Show JARVIS's current settings (all of config.yaml, or one section like "voice", "hud", "brain"), to answer
    "what are your settings?" or before changing something unusual. API keys aren't in here (they're in .env).

    Args:
        section: Optional section name.
    """
    import yaml
    data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    if section:
        if section not in data:
            return f"No section '{section}'. Sections: {', '.join(data)}."
        data = {section: data[section]}
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)[:6000]


@tool()
def set_config_value(section: str, key: str, value: str) -> str:
    """Change ANY setting in config.yaml when change_setting doesn't have it (look first with view_settings).
    E.g. hud/port, voice/max_request_seconds, devops/sites, protocols/work, apps/<name>. Values are YAML: true,
    12, 0.5, "text", [a, b] or {key: value}.

    Args:
        section: Top-level section, e.g. "voice".
        key: Key inside it, e.g. "max_request_seconds".
        value: The new value as YAML.
    """
    import yaml
    if section not in EDITABLE_SECTIONS:
        return f"I can't edit '{section}'. Editable: {', '.join(sorted(EDITABLE_SECTIONS))}."
    if not re.fullmatch(r"[\w .-]{1,40}", key):
        return "That isn't a valid setting name."
    try:
        v = yaml.safe_load(value) if value.strip() else ""
    except yaml.YAMLError as e:
        return f"That value isn't valid: {e}"
    write_config_value(section, key, v)
    _apply_live(section, key, v)
    friendly = next((n for n, (s, k, _, _) in SETTINGS.items() if s == section and k == key), f"{section}.{key}")
    ON_CHANGE(friendly, v)
    live = section in ("assistant", "brain", "hud", "voice") and friendly != f"{section}.{key}"
    return f"Saved {section}.{key} = {v!r}." + ("" if live else " Some settings only take effect after a restart.")


@tool()
def hud_window(action: Literal["show", "hide", "keep_open", "auto_hide"]) -> str:
    """Show or hide the HUD right now ("open your display", "close the HUD"), or set whether it stays open:
    keep_open = stays on screen until the user says to close it; auto_hide = hides when JARVIS goes back to sleep.

    Args:
        action: show, hide, keep_open or auto_hide.
    """
    if action in ("keep_open", "auto_hide"):
        return change_setting("hide_hud_when_idle", "false" if action == "keep_open" else "true") + (
            " The HUD will stay open until you tell me to close it." if action == "keep_open" else "")
    bus.emit("hud_window", action=action)
    return "HUD shown." if action == "show" else "HUD closed."


# ---------------------------------------------------------------- HUD layout

def load_layout() -> dict[str, list[str]]:
    try:
        lay = json.loads(LAYOUT_FILE.read_text(encoding="utf-8"))
        return {k: list(lay.get(k, DEFAULT_LAYOUT[k])) for k in DEFAULT_LAYOUT}
    except (OSError, ValueError):
        return json.loads(json.dumps(DEFAULT_LAYOUT))


def save_layout(lay: dict[str, list[str]]) -> None:
    LAYOUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    LAYOUT_FILE.write_text(json.dumps(lay, indent=1), encoding="utf-8")
    bus.emit("layout", **lay)


@tool()
def customize_hud(panel: Literal[tuple(PANELS)], action: Literal["move_up", "move_down", "move_to_top", "move_to_bottom",  # type: ignore[valid-type]
                  "move_to_left_column", "move_to_right_column", "hide", "show", "reset_all"]) -> str:
    """Rearrange JARVIS's HUD when the user asks ("move the calendar down", "put weather at the top",
    "hide the news ticker", "move GPU to the right side", "reset the layout"). Saved permanently.

    Args:
        panel: Which panel ("clock" is the clock and calendar).
        action: What to do with it.
    """
    lay = load_layout()
    if action == "reset_all":
        save_layout(json.loads(json.dumps(DEFAULT_LAYOUT)))
        return "HUD layout reset to the default."
    if action == "hide":
        if panel not in lay["hidden"]:
            lay["hidden"].append(panel)
    elif action == "show":
        lay["hidden"] = [p for p in lay["hidden"] if p != panel]
    else:
        col = next((c for c in ("left", "right") if panel in lay[c]), None)
        if col is None:
            return f"The {PANELS[panel]} panel has a fixed place; it can only be hidden or shown."
        items = lay[col]
        i = items.index(panel)
        if action == "move_up" and i > 0:
            items[i - 1], items[i] = items[i], items[i - 1]
        elif action == "move_down" and i < len(items) - 1:
            items[i + 1], items[i] = items[i], items[i + 1]
        elif action == "move_to_top":
            items.insert(0, items.pop(i))
        elif action == "move_to_bottom":
            items.append(items.pop(i))
        elif action in ("move_to_left_column", "move_to_right_column"):
            target = "left" if action == "move_to_left_column" else "right"
            if target != col:
                items.pop(i)
                lay[target].append(panel)
    save_layout(lay)
    return f"Done. Left: {', '.join(lay['left'])}. Right: {', '.join(lay['right'])}." + (
        f" Hidden: {', '.join(lay['hidden'])}." if lay["hidden"] else "")
