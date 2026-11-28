"""Voice enrollment: python -m jarvis --enroll NAME [--role trusted|guest]"""

from __future__ import annotations

import numpy as np
from rich.console import Console

from jarvis.config import Config
from jarvis.voice.listen import Recorder
from jarvis.voice.mic import Microphone
from jarvis.voice.voiceid import ENROLL_SENTENCES, ROLES, VoiceID, load_profiles, remove_profile

MIN_CLIP_SECONDS = 1.5
CLIPS_NEEDED = 5


def enroll(cfg: Config, console: Console, name: str, role: str | None) -> None:
    existing = load_profiles()
    if not existing:
        role = "owner"  # the first voice is the owner's
    elif role is None:
        role = "trusted"
    if role == "owner" and existing and name not in existing and any(p["role"] == "owner" for p in existing.values()):
        console.print("[red]There's already an owner. Enroll this person as trusted or guest, "
                      "or remove the owner first with --forget.[/]")
        return

    vid = VoiceID(float(cfg.voice["voice_id_threshold"]))
    mic = Microphone(gain=float(cfg.voice["mic_gain"]), device=cfg.voice["mic_device"])
    rec = Recorder(end_silence=1.0, max_seconds=12)
    console.print(f"\n[bold cyan]Enrolling {name}[/] as [bold]{role}[/]. Read each sentence aloud in your normal voice,\n"
                  "from where you usually sit. It records when you start talking and stops when you pause.\n")
    clips: list[np.ndarray] = []
    try:
        for sentence in ENROLL_SENTENCES:
            if len(clips) == CLIPS_NEEDED:
                break
            for attempt in range(3):
                console.print(f"  [bold]{len(clips) + 1}/{CLIPS_NEEDED}[/]  \"{sentence}\"")
                mic.drain()
                audio = rec.record(mic, start_timeout=10)
                if audio is not None and len(audio) / 16_000 >= MIN_CLIP_SECONDS:
                    clips.append(audio)
                    console.print("        [green]✓ got it[/]")
                    break
                console.print("        [yellow]Didn't catch enough of that, please read it again.[/]")
        if len(clips) < 3:
            console.print("[red]Not enough clear recordings. Check the mic with --mic-test and try again.[/]")
            return

        consistency = vid.enroll(name, clips, role)
        console.print(f"\n[green]Saved {name}'s voiceprint[/] ({len(clips)} clips, consistency {consistency:.2f}).")

        console.print("\nNow say any other sentence to test it:")
        mic.drain()
        audio = rec.record(mic, start_timeout=10)
        if audio is not None:
            m = vid.identify(audio)
            if m.name == name:
                console.print(f"[green]✓ Recognised you as {name}[/] (match {m.score:.2f}, needs {vid.threshold:.2f}).")
            else:
                console.print(f"[yellow]Matched {m.name or 'nobody'} (score {m.score:.2f}, needs {vid.threshold:.2f}).[/] "
                              "If this keeps happening, lower voice_id_threshold in config.yaml a little.")
    finally:
        mic.close()


def list_voices(console: Console) -> None:
    profiles = load_profiles()
    if not profiles:
        console.print("No voices enrolled. JARVIS obeys anyone until you run: python -m jarvis --enroll YourName")
        return
    order = {r: i for i, r in enumerate(ROLES)}
    for n, p in sorted(profiles.items(), key=lambda x: order[x[1]["role"]]):
        console.print(f"  {n:<20} {p['role']}")


def forget(console: Console, name: str) -> None:
    if remove_profile(name):
        console.print(f"Removed {name}'s voiceprint.")
    else:
        console.print(f"[yellow]No enrolled voice called {name}.[/] See: python -m jarvis --voices")
