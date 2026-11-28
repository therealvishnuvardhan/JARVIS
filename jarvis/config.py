"""Loads config.yaml and .env from the project root."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

MODES = ("auto", "fast", "smart")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass
class Config:
    assistant_name: str = "JARVIS"
    user_title: str = "sir"
    user_name: str = ""
    # Hybrid brain: the fast model answers first and hands hard requests to the smart model.
    mode: str = "auto"                      # auto | fast (always fast model) | smart (always smart model)
    fast_model: str = "claude-haiku-5-5"
    fast_effort: str = "low"
    smart_model: str = "claude-opus-5-5"
    smart_effort: str = "medium"
    max_tokens: int = 16000
    max_tool_steps: int = 15
    web_search: bool = True
    refusal_fallback: bool = True
    credit_usd: float = 0.0                 # API credit you bought, to show what's left (0 = don't show)
    apps: dict[str, str] = field(default_factory=dict)
    search_roots: list[str] = field(default_factory=list)
    voice: dict[str, Any] = field(default_factory=lambda: dict(VOICE_DEFAULTS))
    hud: dict[str, Any] = field(default_factory=lambda: dict(HUD_DEFAULTS))
    dev: dict[str, Any] = field(default_factory=lambda: dict(DEV_DEFAULTS))
    devops: dict[str, Any] = field(default_factory=lambda: dict(DEVOPS_DEFAULTS))
    comms: dict[str, Any] = field(default_factory=lambda: dict(COMMS_DEFAULTS))


DEVOPS_DEFAULTS: dict[str, Any] = {
    "enabled": True,            # the guardian runs when anything below is set (Vercel needs VERCEL_TOKEN in .env)
    "sites": [],                # URLs to check for downtime, e.g. ["https://myapp.vercel.app"]
    "github_repos": [],         # "owner/repo" to watch GitHub Actions on (uses the gh CLI login)
    "poll_seconds": 60,
}

COMMS_DEFAULTS: dict[str, Any] = {
    "default_country_code": "91",   # added to phone numbers saved without one (WhatsApp needs it)
}


HUD_DEFAULTS: dict[str, Any] = {
    "enabled": True,          # show the sci-fi HUD in voice mode (typed mode: python -m jarvis --hud)
    "theme": "reactor",       # reactor (blue arc reactor) | hologram (gold globe); press T in the HUD to switch
    "fullscreen": True,
    "hide_when_idle": True,   # minimise the HUD when JARVIS goes back to sleep
    "port": 8765,
    "hotkey": "ctrl+alt+j",   # wakes JARVIS from anywhere ("" to turn off)
    "weather_city": "",       # e.g. "Hyderabad": shows the weather panel (Open-Meteo, free, no key)
}

DEV_DEFAULTS: dict[str, Any] = {
    "projects_root": "~/Projects",   # where "start a project on X" creates folders
    "editor": "antigravity",         # antigravity | vscode | cursor, or a command on PATH
    "watch_interval": 4,             # seconds between checks while watching a project for errors
}


VOICE_DEFAULTS: dict[str, Any] = {
    "wake_threshold": 0.5,           # 0-1: higher = fewer false wakes, but you may need to repeat yourself
    "mic_gain": 1.0,                 # software boost for a quiet mic (python -m jarvis --mic-test suggests one)
    "mic_device": None,              # None = Windows default microphone, or a device name / number
    "stt_model": "large-v3-turbo",   # Whisper model on the GPU
    "stt_device": "auto",            # auto | cuda | cpu
    "stt_cpu_model": "small.en",     # used when the GPU isn't available
    "end_silence": 0.9,              # seconds of silence that end your request
    "max_request_seconds": 20,
    "follow_up_seconds": 6,          # keep listening this long after a reply, without the wake word
    "tts_voice": "en-GB-RyanNeural",
    "tts_rate": "+5%",
    "clap_wake": True,               # a double clap wakes JARVIS too
    "clap_sensitivity": 1.0,         # higher = quieter claps count (and more false wakes)
    "voice_id": True,                # only obey enrolled voices (once at least one is enrolled)
    "voice_id_threshold": 0.55,      # 0-1 voice match needed; --mic-test shows your scores
    "strangers": "ignore",           # ignore | guest (unknown voices may use safe actions only)
}


def load_config(path: Path | None = None) -> Config:
    load_dotenv(ROOT / ".env")
    path = path or ROOT / "config.yaml"
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    a = raw.get("assistant") or {}
    b = raw.get("brain") or {}
    d = Config()
    mode = str(b.get("mode", d.mode)).lower()
    return Config(
        assistant_name=a.get("name", d.assistant_name),
        user_title=a.get("user_title", d.user_title),
        user_name=a.get("user_name", d.user_name) or "",
        mode=mode if mode in MODES else d.mode,
        fast_model=b.get("fast_model", d.fast_model),
        fast_effort=b.get("fast_effort", d.fast_effort),
        smart_model=b.get("smart_model", b.get("model", d.smart_model)),
        smart_effort=b.get("smart_effort", b.get("effort", d.smart_effort)),
        max_tokens=int(b.get("max_tokens", d.max_tokens)),
        max_tool_steps=int(b.get("max_tool_steps", d.max_tool_steps)),
        web_search=bool(b.get("web_search", d.web_search)),
        refusal_fallback=bool(b.get("refusal_fallback", d.refusal_fallback)),
        credit_usd=float((raw.get("billing") or {}).get("credit_usd", d.credit_usd) or 0),
        apps={str(k).lower(): str(v) for k, v in (raw.get("apps") or {}).items()},
        search_roots=[str(p) for p in (raw.get("search_roots") or [])],
        voice={**VOICE_DEFAULTS, **(raw.get("voice") or {})},
        hud={**HUD_DEFAULTS, **(raw.get("hud") or {})},
        dev={**DEV_DEFAULTS, **(raw.get("dev") or {})},
        devops={**DEVOPS_DEFAULTS, **(raw.get("devops") or {})},
        comms={**COMMS_DEFAULTS, **(raw.get("comms") or {})},
    )
