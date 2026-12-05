"""Stark mode tools: hand-tracking camera mode with repulsors, air drawing, 3D holograms and an air mouse."""

from __future__ import annotations

import json
from typing import Literal

from jarvis.events import bus
from jarvis.tools.registry import tool

SHAPES = {"box": ("size",), "cylinder": ("radius", "height"), "sphere": ("radius",), "cone": ("radius", "height"),
          "torus": ("radius", "tube"), "capsule": ("radius", "height")}
LAST_MODEL: dict = {}


@tool()
def stark_mode(action: Literal["on", "off", "switch_mode"],
               mode: Literal["repulsor", "draw", "hologram", "mouse"] = "repulsor") -> str:
    """Iron Man "Stark mode": turns on the webcam and tracks the user's hands on the HUD.
    Modes: repulsor (open palm charges a repulsor in their hand, push the palm forward to fire), draw (pinch
    to draw in the air; thumbs-up sends it to the whiteboard), hologram (grab, rotate, resize a 3D model with
    their hands; thumbs-up exports an STL for 3D printing), mouse (control the Windows cursor with a finger,
    pinch to click). Swiping two fingers (✌) left/right switches to the previous/next mode. Use for "turn on Stark mode", "repulsors",
    "let me draw in the air", "air mouse", "stop Stark mode".

    Args:
        action: on, off or switch_mode.
        mode: Which mode.
    """
    from jarvis import stark
    if action == "off":
        if not stark.ENGINE.on:
            return "Stark mode is already off."
        stark.ENGINE.stop()
        return "Stark mode off; camera released."
    if action == "switch_mode" and stark.ENGINE.on:
        stark.ENGINE.set_mode(mode)
        return f"Switched to {mode} mode."
    res = stark.ENGINE.start(mode)
    if res not in ("on", "already on"):
        return res
    tips = {"repulsor": "Open your palm to the camera to charge the repulsor, then push it forward to fire.",
            "draw": "Pinch thumb and index to draw; thumbs-up sends it to the whiteboard, thumbs-down undoes.",
            "hologram": "Make a fist to grab and rotate, pinch to move, pinch both hands to resize, thumbs-up "
                        "to export for 3D printing.",
            "mouse": "Your index finger is the cursor; pinch to click, hold the pinch to drag, fist to scroll."}
    return f"Stark mode {res}, {mode} mode. {tips[mode]} Swipe two fingers left or right to switch modes."


@tool()
def stark_view(lighting: Literal["", "hologram", "studio", "neon", "blueprint", "sunset", "xray", "gold"] = "",
               vision: Literal["", "normal", "night", "thermal", "xray", "blueprint", "off"] = "",
               labels: Literal["", "on", "off"] = "", explode: float = -1, wrist_display: Literal["", "on", "off"] = "",
               reset: bool = False) -> str:
    """Change how Stark mode looks: lighting of 3D holograms/molecules/graphs (hologram, studio, neon, blueprint,
    sunset, xray, gold), camera vision filter (normal, night vision, thermal, xray, blueprint, off), atom labels,
    explode/split a molecule (0 = together, 1-3 = pulled apart), the wrist display, or reset the view.
    The user can also cycle lighting with 🤟 and switch vision with the HUD buttons.

    Args:
        lighting: 3D lighting preset.
        vision: Camera filter.
        labels: Atom/axis labels on or off.
        explode: Molecule split amount 0-3 (-1 = leave as is).
        wrist_display: The holographic wrist display on the left hand.
        reset: Reset rotation/zoom.
    """
    ev = {k: v for k, v in (("lighting", lighting), ("vision", vision), ("labels", labels),
                            ("wrist", wrist_display)) if v}
    if explode >= 0:
        ev["explode"] = max(0.0, min(3.0, explode))
    if reset:
        ev["reset"] = True
    if not ev:
        return "Nothing to change."
    bus.emit("stark_view", **ev)
    return "View updated: " + ", ".join(f"{k} {v}" for k, v in ev.items()) + "."


@tool()
def stark_snapshot() -> str:
    """Save a picture of the Stark mode screen (camera view with hands, repulsors, holograms) to Pictures/JARVIS."""
    bus.emit("stark_view", snapshot=True)
    return "Snapshot taken; it's in Pictures/JARVIS."


def _ghost_tier(args):
    from jarvis.tools.registry import Tier
    return Tier.CONFIRM if args.get("action") == "disengage" else Tier.SAFE


@tool(tier=_ghost_tier, confirm="Disengage Ghost Protocol and stand down the sentry")
def ghost_protocol(action: Literal["engage", "disengage", "status"]) -> str:
    """Ghost Protocol, a security lockdown: the HUD goes red with a danger alarm and siren; JARVIS hides the
    desktop, wipes the clipboard, takes a webcam photo + screenshot as evidence, alerts the owner's WhatsApp,
    arms a camera sentry that raises the alarm (with a photo) if anyone moves in front of the laptop, and can
    lock the PC (settings in config section 'ghost'). Use for "initiate/engage Ghost Protocol", "lockdown",
    "I'm stepping away, guard the laptop". Disengaging needs the owner's confirmation.

    Args:
        action: engage, disengage or status.
    """
    from jarvis import ghost
    if action == "engage":
        return ghost.PROTOCOL.engage()
    if action == "disengage":
        return ghost.PROTOCOL.disengage()
    return ghost.PROTOCOL.status()


@tool()
def list_cameras() -> str:
    """List the webcams connected right now (number + resolution) and which one JARVIS uses. To switch, use
    change_setting(camera, "<number>") or "auto" (auto prefers a plugged-in external/USB webcam)."""
    from jarvis import camera
    cams = camera.probe(force=True)
    if not cams:
        return "No camera responds. Check it's plugged in and allowed in Windows Settings > Privacy > Camera."
    chosen = camera.choose()
    return "\n".join(f"Camera {c['index']}: {c['width']}x{c['height']}" + ("  <- in use" if c["index"] == chosen else "")
                     for c in cams) + ("\n(With more than one, the highest number is usually the external USB webcam.)"
                                        if len(cams) > 1 else "")


SOUND_EXTS = (".mp3", ".wav", ".ogg", ".m4a")


@tool()
def set_ghost_sound(path: str = "") -> str:
    """Use the user's own sound file as the Ghost Protocol alarm (played when it engages and on intruder alerts),
    e.g. a siren they downloaded or recorded. Empty path = back to the built-in synthesized siren.

    Args:
        path: Full path to an .mp3/.wav/.ogg/.m4a file (use find_files to locate it).
    """
    import os
    import shutil
    from pathlib import Path
    folder = Path(__file__).resolve().parents[1] / "hud" / "static" / "sounds"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("ghost_siren.*"):
        old.unlink()
    if not path:
        return "Back to the built-in siren."
    src = Path(os.path.expanduser(path.strip().strip('"')))
    if not src.is_file() or src.suffix.lower() not in SOUND_EXTS:
        return "That isn't an mp3, wav, ogg or m4a file I can find."
    if src.stat().st_size > 15_000_000:
        return "That file is over 15 MB; trim it to the part you want."
    shutil.copy2(src, folder / f"ghost_siren{src.suffix.lower()}")
    bus.emit("ghost_sound", ext=src.suffix.lower())
    return f"Done: Ghost Protocol will now use {src.name} as its alarm."


@tool()
def hologram_model(name: str, parts_json: str) -> str:
    """Build a 3D model as a hologram in Stark mode, for the user to inspect with their hands and export as an
    STL for 3D printing. Compose it from primitive parts (units: millimetres, Y is up, the model sits on y=0).

    parts_json is a JSON list of parts, e.g.
    [{"shape":"cylinder","radius":30,"height":6,"pos":[0,3,0]},
     {"shape":"box","size":[10,40,10],"pos":[0,26,0],"rot":[0,0,15]},
     {"shape":"torus","radius":20,"tube":3,"pos":[0,50,0],"rot":[90,0,0]}]
    Shapes: box(size [x,y,z]), cylinder(radius, height, optional radius_top), sphere(radius), cone(radius,
    height), torus(radius, tube), capsule(radius, height). Optional: pos [x,y,z], rot [x,y,z] in degrees,
    color "#hex". Up to 80 parts. Parts are unioned (no holes), so design printable, touching shapes.

    Args:
        name: Model name, e.g. "phone stand".
        parts_json: The parts as JSON.
    """
    try:
        parts = json.loads(parts_json)
        assert isinstance(parts, list) and 0 < len(parts) <= 80
    except Exception:
        return "parts_json must be a JSON list of 1-80 parts."
    clean = []
    for i, p in enumerate(parts):
        if not isinstance(p, dict) or p.get("shape") not in SHAPES:
            return f"Part {i + 1}: shape must be one of {', '.join(SHAPES)}."
        missing = [k for k in SHAPES[p["shape"]] if k not in p]
        if missing:
            return f"Part {i + 1} ({p['shape']}) needs {', '.join(missing)}."
        clean.append({k: p[k] for k in ("shape", "size", "radius", "radius_top", "height", "tube", "pos", "rot",
                                        "color") if k in p})
    LAST_MODEL.clear()
    LAST_MODEL.update(name=name, parts=clean)
    bus.emit("hologram", name=name, parts=clean)
    from jarvis import stark
    if not stark.ENGINE.on:
        res = stark.ENGINE.start("hologram")
        if res not in ("on", "already on"):
            return f"Model ready, but the camera didn't start ({res}). It's on the HUD anyway."
    else:
        stark.ENGINE.set_mode("hologram")
    return (f"The {name} hologram is up ({len(clean)} parts). Fist to grab and rotate, pinch with both hands "
            f"to resize, thumbs-up to export an STL for 3D printing.")
