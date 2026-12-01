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
        # re-enrolling someone keeps their role (re-enrolling the owner must not demote them)
        same = next((p for n, p in existing.items() if n.lower() == name.lower()), None)
        role = same["role"] if same else "trusted"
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


def learn_others(cfg: Config, console: Console, seconds: int = 60) -> None:
    """Teach voice ID what is NOT you: play a video, podcast or TV with people talking for a minute."""
    import time
    vid = VoiceID(float(cfg.voice["voice_id_threshold"]))
    mic = Microphone(gain=float(cfg.voice["mic_gain"]), device=cfg.voice["mic_device"])
    rec = Recorder(end_silence=0.6, max_seconds=4)
    console.print(f"[bold cyan]Learning other voices for {seconds} s.[/] Play a YouTube video, a podcast or the TV "
                  "with people talking, and don't speak yourself.\n")
    end, n = time.monotonic() + seconds, 0
    try:
        while time.monotonic() < end:
            audio = rec.record(mic, start_timeout=3)
            if audio is not None and len(audio) / 16_000 >= 1.5:
                m = vid.identify(audio)
                vid.add_impostor(audio)
                n += 1
                console.print(f"  learned clip {n} (it scored {m.score:.2f} against you)")
    finally:
        mic.close()
    console.print(f"\n[green]Learned {n} clips of other voices.[/] JARVIS will now ignore voices like those.")


def learn_echo(cfg: Config, console: Console) -> None:
    """Play JARVIS's own voice and record it through the mic: that echo is definitely not you."""
    import threading
    import time
    from jarvis.voice.tts import Speaker
    v = cfg.voice
    vid = VoiceID(float(v["voice_id_threshold"]))
    mic = Microphone(gain=float(v["mic_gain"]), device=v["mic_device"])
    sp = Speaker(v["tts_voice"], v["tts_rate"], v["tts_pitch"], bool(v["tts_effect"]), v["tts_engine"],
                 v["kokoro_voice"], float(v["kokoro_speed"]))
    lines = [f"Hey {cfg.address}, sounds good. I'll be right here if you need me.",
             "Ooh, fun one. Let me plan that out. Okay so, from what I'm seeing, the build passed and everything's green.",
             "Powering down. Shout if you need me. It's twenty seven degrees outside, overcast, with a chance of rain.",
             "Honestly? I'd go with the second option. It's cheaper, faster, and the reviews are much better.",
             "Good evening! All systems online. You've got two meetings tomorrow and seven unread emails."]
    console.print("Stay quiet for about 25 seconds while JARVIS talks to itself…")
    chunks: list = []
    stop = threading.Event()

    def record() -> None:
        mic.drain()
        while not stop.is_set():
            c = mic.read(timeout=0.2)
            if c is not None:
                chunks.append(c)
    t = threading.Thread(target=record, daemon=True)
    t.start()
    for line in lines:
        sp.say(line)
    time.sleep(0.4)
    stop.set()
    t.join()
    mic.close()
    audio = np.concatenate(chunks).astype(np.float32) / 32768.0
    seg, n = 16_000 * 2, 0
    for i in range(0, len(audio) - seg, seg):
        piece = audio[i:i + seg]
        if np.sqrt(np.mean(piece ** 2)) > 0.01:
            vid.add_impostor(piece)
            n += 1
    still = sum(1 for i in range(0, len(audio) - seg, seg) if vid.identify(audio[i:i + seg]).name)
    console.print(f"[green]Learned {n} clips of JARVIS's own voice.[/] Echo clips still accepted as you: {still}.")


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
