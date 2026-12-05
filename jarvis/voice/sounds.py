"""Short UI sounds made in code, so there are no audio files to ship."""

from __future__ import annotations

import numpy as np
import sounddevice as sd

RATE = 24_000


def _tone(freqs: list[float], length: float = 0.07, volume: float = 0.25) -> np.ndarray:
    parts = []
    for f in freqs:
        t = np.linspace(0, length, int(RATE * length), endpoint=False)
        envelope = np.minimum(1, np.minimum(t, length - t) * 60)  # soft edges, no clicks
        parts.append(np.sin(2 * np.pi * f * t) * envelope * volume)
    return np.concatenate(parts).astype(np.float32)


WAKE = _tone([880, 1320])     # rising: "I'm listening"
DONE = _tone([1320, 880])     # falling: "got it"
SLEEP = _tone([660, 440], 0.09)


def play(sound: np.ndarray, wait: bool = True) -> None:
    from jarvis.voice.audiodev import AUDIO_LOCK
    try:
        from jarvis.voice import aec
        from jarvis.voice.audiodev import pick_output
        with AUDIO_LOCK:   # not while the audio device is switching
            sd.play(sound, RATE, device=pick_output())
        if aec.AEC:   # let the echo canceller remove the chime from the mic too
            aec.AEC.push_reference(sound, RATE, None)
        if wait:
            sd.wait()
    except Exception:
        pass   # a chime is never worth crashing over
