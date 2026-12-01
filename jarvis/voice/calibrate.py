"""Voice ID calibration with your real voice (python -m jarvis --voice-calibrate).

JARVIS asks (out loud) for a few phrases, then measures how well two scoring methods separate you from
JARVIS's own echo through this mic:
  raw      : cosine similarity to your voiceprint
  centered : the same after removing what ALL voices through this mic share ("mic colour")
It picks the method and thresholds that accept you and reject the echo, saves them in config.yaml, and adds
your fresh samples to your voiceprint.
"""

from __future__ import annotations

import time

import numpy as np

from jarvis.config import Config
from jarvis.tools.settings import write_config_value
from jarvis.voice.listen import Recorder
from jarvis.voice.mic import Microphone
from jarvis.voice.tts import Speaker
from jarvis.voice.voiceid import VoiceID, save_profile

PHRASES = ["Hey Jarvis, what's the weather like today?", "Open Chrome and play some music.",
           "Remind me to call my friend tomorrow evening.", "Jarvis, how are my deployments doing?"]


def calibrate(cfg: Config, console, owner: str) -> dict:
    v = cfg.voice
    vid = VoiceID(float(v["voice_id_threshold"]))
    if owner not in vid.profiles or vid._impostors is None:
        console.print("[red]Enroll first (--enroll) and run --learn-echo.[/]")
        return {}
    sp = Speaker(v["tts_voice"], v["tts_rate"], v["tts_pitch"], bool(v["tts_effect"]), v["tts_engine"],
                 v["kokoro_voice"], float(v["kokoro_speed"]))
    mic = Microphone(gain=float(v["mic_gain"]), device=v["mic_device"])
    rec = Recorder(end_silence=0.9, max_seconds=8)
    clips = []
    try:
        mic.paused = True
        sp.say(f"Quick voice check, {cfg.address}. After each beep, please repeat what I say.")
        for phrase in PHRASES:
            mic.paused = True
            sp.say(f"Please say: {phrase}")
            time.sleep(0.25)
            from jarvis.voice import sounds
            sounds.play(sounds.WAKE)
            mic.paused = False
            mic.drain()
            audio = rec.record(mic, start_timeout=8)
            console.print(f"  {phrase}  ->  " + (f"{len(audio) / 16000:.1f}s" if audio is not None else "nothing heard"))
            if audio is not None and len(audio) / 16000 >= 1.0:
                clips.append(audio)
        mic.paused = True
        sp.say("Thanks! Crunching the numbers.")
    finally:
        mic.close()
    if len(clips) < 2:
        console.print("[red]Not enough speech recorded.[/]")
        return {}

    own = vid.profiles[owner]["vec"]
    imp = vid._impostors
    you = np.array([vid.embed(c) for c in clips])
    mu = imp.mean(axis=0)

    def norm(x):
        return x / (np.linalg.norm(x, axis=-1, keepdims=True) + 1e-9)

    # leave-one-out for the echo clips so each is scored against the rest of the pool
    raw_you = you @ own
    raw_you_imp = np.array([np.sort(imp @ y)[-3:].mean() for y in you])
    raw_echo = imp @ own
    c_own, c_you, c_imp = norm(own - mu), norm(you - mu), norm(imp - mu)
    cen_you = c_you @ c_own
    cen_echo = c_imp @ c_own
    res = {
        "raw": (raw_you.min(), raw_echo.max()),
        "centered": (cen_you.min(), cen_echo.max()),
    }
    console.print(f"\n  raw       you {raw_you.min():.2f}-{raw_you.max():.2f}   echo max {raw_echo.max():.2f}   "
                  f"(you vs echo-likeness {raw_you_imp.mean():.2f})")
    console.print(f"  centered  you {cen_you.min():.2f}-{cen_you.max():.2f}   echo max {cen_echo.max():.2f}")
    gap_raw, gap_cen = raw_you.min() - raw_echo.max(), cen_you.min() - cen_echo.max()
    method = "centered" if gap_cen > gap_raw else "raw"
    lo, hi = res[method]
    gap = lo - hi
    if gap > 0:
        thr = round(float(hi + gap * 0.4), 2)       # nearer the echo side: forgiving for you, still rejects echo
        verdict = "separates you from the echo"
    else:
        thr = round(float(lo - 0.03), 2)
        verdict = "can't fully separate you from the echo on this mic; set to accept you"
    write_config_value("voice", "voice_id_method", method)
    write_config_value("voice", "voice_id_threshold", thr)
    # the echo comparison only helps when it separates you; otherwise it would lock you out
    write_config_value("voice", "voice_id_margin", 0.0 if (method == "raw" and gap > 0) else -1.0)
    # strengthen the voiceprint with these real-world samples
    new = norm(own * 2 + you.sum(axis=0))
    save_profile(owner, new, vid.profiles[owner]["role"])
    console.print(f"\n[green]Using '{method}' scoring, threshold {thr}[/]: it {verdict}. Voiceprint updated with "
                  f"{len(clips)} fresh samples.")
    return {"method": method, "threshold": thr, "gap": float(gap)}
