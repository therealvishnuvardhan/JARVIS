"""Phases 8-12: memory, morning briefing, protocols + lights, study helpers, food, and looking at the screen."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from jarvis import memory
from jarvis.config import DATA_DIR
from jarvis.tools.registry import Tier, tool

CFG = None  # set by load_tools


# ---------------------------------------------------------------- Phase 8: memory

@tool()
def remember(fact: str) -> str:
    """Save something worth remembering about the user for future conversations: preferences, people in their
    life, birthdays, goals, projects, habits. Phrase it as a short fact ("Vishnu's sister is Priya").

    Args:
        fact: The fact, in one short sentence.
    """
    memory.remember(fact)
    return f"Remembered: {fact}"


@tool()
def recall(about: str = "") -> str:
    """Look up what you remember about the user, and what you talked about before (last 30 days).

    Args:
        about: A topic or name. Empty for the most recent things.
    """
    facts = memory.recall(about)
    past = memory.past_conversations(about, 30, 8)
    out = []
    if facts:
        out.append("Facts:\n" + "\n".join(f"[{i}] {t} (since {c[:10]})" for i, t, c in facts))
    if past:
        out.append("Past conversations:\n" + "\n".join(f"{at.replace('T', ' ')}: they said \"{s}\" / you said \"{r[:160]}\"" for at, s, r in past))
    return "\n\n".join(out) or "Nothing remembered about that yet."


@tool(tier=Tier.CONFIRM, confirm="Forget memories matching \"{about}\"")
def forget(about: str) -> str:
    """Delete remembered facts (by id number from recall, or by matching text) when the user asks you to forget.

    Args:
        about: Fact id, or words the facts contain.
    """
    n = memory.forget(about)
    return f"Forgot {n} memor{'y' if n == 1 else 'ies'}."


@tool()
def daily_briefing() -> str:
    """Everything for a morning briefing: weather, today's calendar and tasks, unread mail, deployments, headlines.
    Summarise it in a warm, natural way (a few sentences, the important things first)."""
    from jarvis.hud import feeds
    parts = [f"Now: {datetime.now():%A %d %B, %I:%M %p}"]
    city = (CFG.hud.get("weather_city") if CFG else "") or ""
    try:
        if city:
            w = feeds.weather(*feeds.geocode(city))
            parts.append(f"Weather in {w['city']}: {round(w['temp'])}°C {w['condition']}, feels {round(w['feels'])}°, high "
                         f"{round(w['days'][0]['hi'])}°, rain chance {w['days'][0]['rain']}%, air quality {w['aqi']}.")
    except Exception as e:
        parts.append(f"(weather unavailable: {e})")
    try:
        s = feeds.schedule()
        if s and s.get("connected"):
            ev = [f"{e['time']} {e['title']}" for e in s["events"] if e["day"] == "TODAY"]
            parts.append("Today's calendar: " + ("; ".join(ev) if ev else "nothing scheduled"))
            if s.get("tasks"):
                parts.append("Open tasks: " + "; ".join(t["title"] for t in s["tasks"][:5]))
            if s.get("unread") is not None:
                parts.append(f"Unread emails: {s['unread']}")
    except Exception:
        pass
    try:
        d = feeds.devops()
        if d and d.get("connected"):
            parts.append(f"Deployments: {d['failed_24h']} failed in the last day, {d['building']} building.")
    except Exception:
        pass
    try:
        parts.append("Headlines: " + " | ".join(n["title"] for n in feeds.news()[:3]))
    except Exception:
        pass
    facts = memory.recall("", 5)
    if facts:
        parts.append("Things you know about them: " + "; ".join(f[1] for f in facts))
    return "\n".join(parts)


# ---------------------------------------------------------------- Phase 9: protocols, lights, home

def _hex(color: str) -> str:
    named = {"red": "ff2020", "green": "20ff60", "blue": "1e6bff", "cyan": "00e5ff", "purple": "9b30ff", "pink": "ff3fa4",
             "orange": "ff8c00", "yellow": "ffd400", "white": "ffffff", "warm": "ffb070", "off": "000000", "gold": "ffb347"}
    c = color.strip().lower().lstrip("#")
    return named.get(c, c if re.fullmatch(r"[0-9a-f]{6}", c) else "1e6bff")


@tool()
def set_lights(color: str, brightness: int = 100) -> str:
    """Change the room/PC lighting colour: RGB devices through OpenRGB, and smart lights through Home Assistant
    (whichever is set up). Use "off" to turn them off.

    Args:
        color: A colour name (red, blue, cyan, purple, warm, white, off...) or a hex code like #ff8800.
        brightness: 0-100.
    """
    hexc, done, problems = _hex(color), [], []
    try:  # OpenRGB (keyboard, case fans, RAM, strips): run OpenRGB with its SDK server enabled
        from openrgb import OpenRGBClient
        from openrgb.utils import RGBColor
        client = OpenRGBClient(name="JARVIS")
        scale = max(0, min(100, brightness)) / 100
        rgb = RGBColor(*(int(int(hexc[i:i + 2], 16) * scale) for i in (0, 2, 4)))
        for dev in client.devices:
            dev.set_color(rgb)
        done.append(f"{len(client.devices)} RGB device(s)")
    except Exception as e:
        problems.append(f"OpenRGB not reachable ({type(e).__name__})")
    url, token = os.environ.get("HA_URL", "").rstrip("/"), os.environ.get("HA_TOKEN", "")
    lights = (CFG.home.get("lights") if CFG else []) or []
    if url and token and lights:
        import urllib.request
        for entity in lights:
            off = hexc == "000000"
            body = {"entity_id": entity} if off else {"entity_id": entity, "rgb_color": [int(hexc[i:i + 2], 16) for i in (0, 2, 4)],
                                                      "brightness_pct": brightness}
            req = urllib.request.Request(f"{url}/api/services/light/{'turn_off' if off else 'turn_on'}",
                                         data=json.dumps(body).encode(), method="POST",
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=8).read()
                done.append(entity)
            except Exception as e:
                problems.append(f"{entity}: {e}")
    elif not done:
        problems.append("Home Assistant not set up (HA_URL/HA_TOKEN in .env and home.lights in config.yaml)")
    if done:
        return f"Lights set to #{hexc} on " + ", ".join(done) + "."
    return "I couldn't reach any lights: " + "; ".join(problems) + ". For PC RGB, install OpenRGB and turn on its SDK server."


def _protocols() -> dict[str, dict[str, Any]]:
    return (CFG.protocols if CFG else {}) or {}


def _protocol_tier(args: dict) -> Tier:
    p = _protocols().get(str(args.get("name", "")).lower(), {})
    return Tier.CONFIRM if p.get("close") else Tier.SAFE


@tool(tier=_protocol_tier, confirm="Run the {name} protocol (it closes some apps)")
def run_protocol(name: str) -> str:
    """Run one of the user's routines ("work protocol", "gaming mode", "night mode", "focus mode"): opens and closes
    apps, sets volume, brightness and lights in one go. Protocols are defined in config.yaml under protocols:.

    Args:
        name: The protocol name, e.g. work, gaming, night, focus.
    """
    from jarvis.tools import apps, system
    protos = _protocols()
    p = protos.get(name.lower().replace(" protocol", "").replace(" mode", "").strip())
    if not p:
        return f"No protocol called '{name}'. I have: {', '.join(protos) or 'none'} (config.yaml > protocols)."
    did = []
    for a in p.get("close", []) or []:
        did.append(apps.close_app(a))
    for a in p.get("open", []) or []:
        did.append(apps.open_app(a))
    for u in p.get("urls", []) or []:
        did.append(apps.open_url(u))
    if "volume" in p:
        did.append(system.set_volume(int(p["volume"])))
    if "brightness" in p:
        did.append(system.set_brightness(int(p["brightness"])))
    if p.get("lights"):
        did.append(set_lights(str(p["lights"])))
    return f"{name} protocol done:\n" + "\n".join(f"- {d}" for d in did)


# ---------------------------------------------------------------- Phase 11: study + food

STUDY_DIR = DATA_DIR / "study"


@tool()
def save_flashcards(topic: str, cards: list[str]) -> str:
    """Save flashcards for a topic (make them from the user's notes, a PDF or your own knowledge).

    Args:
        topic: e.g. "Operating Systems - Scheduling".
        cards: Each card as "question || answer".
    """
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    f = STUDY_DIR / (re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-") + ".json")
    old = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    new = [{"q": c.split("||")[0].strip(), "a": c.split("||", 1)[1].strip(), "right": 0, "wrong": 0}
           for c in cards if "||" in c]
    f.write_text(json.dumps(old + new, indent=1, ensure_ascii=False), encoding="utf-8")
    return f"Saved {len(new)} cards to '{topic}' ({len(old) + len(new)} total)."


@tool()
def flashcards(topic: str = "", count: int = 5) -> str:
    """Get flashcards to quiz the user (weakest cards first). Ask one question at a time, wait for the answer,
    then tell them if they're right and record it with score_flashcard. Empty topic lists the decks.

    Args:
        topic: Deck name (or part of it).
        count: How many cards.
    """
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    decks = sorted(STUDY_DIR.glob("*.json"))
    if not topic:
        return "Decks: " + (", ".join(d.stem for d in decks) or "none yet")
    deck = next((d for d in decks if topic.lower().replace(" ", "-") in d.stem), None)
    if not deck:
        return f"No deck matching '{topic}'. Decks: {', '.join(d.stem for d in decks) or 'none'}."
    cards = json.loads(deck.read_text(encoding="utf-8"))
    cards.sort(key=lambda c: c["right"] - 2 * c["wrong"])
    return f"Deck {deck.stem}:\n" + "\n".join(f"Q: {c['q']}\nA: {c['a']}" for c in cards[:max(1, count)])


@tool()
def score_flashcard(topic: str, question: str, correct: bool) -> str:
    """Record whether the user got a flashcard right, so weak cards come up more often.

    Args:
        topic: Deck name.
        question: The question text (or its start).
        correct: Whether they got it right.
    """
    deck = next((d for d in STUDY_DIR.glob("*.json") if topic.lower().replace(" ", "-") in d.stem), None)
    if not deck:
        return "Deck not found."
    cards = json.loads(deck.read_text(encoding="utf-8"))
    for c in cards:
        if c["q"].lower().startswith(question.lower()[:30]):
            c["right" if correct else "wrong"] += 1
            break
    deck.write_text(json.dumps(cards, indent=1, ensure_ascii=False), encoding="utf-8")
    return "Noted."


@tool()
def order_food(dish: str = "", app: Literal["swiggy", "zomato"] = "swiggy") -> str:
    """Open Swiggy or Zomato to order food: search a dish, or open the user's usual order ("order my usual").
    You never pay; the user confirms and pays in the app.

    Args:
        dish: What to search for, or "usual" for their saved usual order.
        app: swiggy or zomato.
    """
    usual = ((CFG.food if CFG else {}) or {}).get("usual") or {}
    if dish.strip().lower() in ("usual", "my usual", "the usual") and usual.get("url"):
        webbrowser.open(usual["url"])
        return f"Opened your usual: {usual.get('name', 'saved order')}. Check the cart and pay in the app."
    url = (f"https://www.swiggy.com/search?query={quote(dish)}" if app == "swiggy" else
           f"https://www.zomato.com/search?q={quote(dish)}") if dish else (
           "https://www.swiggy.com" if app == "swiggy" else "https://www.zomato.com")
    webbrowser.open(url)
    return f"Opened {app.title()}" + (f" with '{dish}'" if dish else "") + ". Pick and pay there; I never pay for you."


# ---------------------------------------------------------------- Phase 12: see the screen

@tool()
def look_at_screen(question: str = "What's on the screen?") -> dict:
    """Take a screenshot of the user's main screen and look at it, to answer questions about what they're seeing
    (an error message, a chart, a form, a page they want summarised).

    Args:
        question: What to look for.
    """
    import mss
    from PIL import Image
    with mss.mss() as s:
        shot = s.grab(s.monitors[1])
        img = Image.frombytes("RGB", shot.size, shot.rgb)
    img.thumbnail((1568, 1568))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return {"image_png_b64": base64.b64encode(buf.getvalue()).decode(), "text": f"Screenshot of the main screen. Task: {question}"}
