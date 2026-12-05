"""Acoustic echo cancellation + noise suppression for the microphone (WebRTC's audio processing, the same as in
video-call apps, via the livekit package).

Everything JARVIS plays is fed in as a 'reference', stamped with the moment it actually comes out of the speaker.
For every 10 ms of microphone audio, the canceller gets exactly the reference that was playing at that moment
(slightly ahead, which it can handle, never behind, which it can't), learns how that sound reaches the mic
(speaker -> room -> mic) and subtracts it. Feeding it on a plain first-in-first-out basis drifted out of step
(sound is handed to the sound card faster than it plays) and made it suppress the user instead."""

from __future__ import annotations

import logging
import threading
import time

import numpy as np

log = logging.getLogger(__name__)
RATE = 16_000
FRAME = 160          # WebRTC works in 10 ms frames
LEAD = 0.08          # feed the reference this far ahead of the mic (absorbs timing estimates; must never lag)


class EchoCanceller:
    def __init__(self, noise_suppression: bool = True, delay_ms: int = 80) -> None:
        from livekit import rtc
        self._rtc = rtc
        self.apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=noise_suppression,
                                             high_pass_filter=True, auto_gain_control=False)
        self.apm.set_stream_delay_ms(delay_ms)
        self._lock = threading.Lock()
        self._t0 = time.monotonic()               # time of _buf[0]
        self._buf = np.zeros(0, np.int16)         # what the speaker plays, on a timeline at 16 kHz

    def push_reference(self, audio: np.ndarray, sr: int, play_at: float | None = None) -> None:
        """Audio JARVIS is playing (int16 or float, any rate). play_at = when its first sample is heard."""
        from scipy.signal import resample_poly
        a = audio.astype(np.float32)
        if audio.dtype == np.int16:
            a /= 32768.0
        if sr != RATE:
            g = np.gcd(int(sr), RATE)
            a = resample_poly(a, RATE // g, int(sr) // g)
        pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16)
        t = time.monotonic() if play_at is None else play_at
        with self._lock:
            now = time.monotonic()
            if now - self._t0 > 3:                 # forget anything older than ~2 s
                drop = int((now - 2 - self._t0) * RATE)
                if drop > 0:
                    self._buf = self._buf[drop:]
                    self._t0 += drop / RATE
            pos = int(round((t - self._t0) * RATE))
            if pos < 0:
                pcm, pos = pcm[-pos:], 0
            end = pos + len(pcm)
            if end > len(self._buf):
                self._buf = np.concatenate([self._buf, np.zeros(end - len(self._buf), np.int16)])
            self._buf[pos:end] = pcm

    def _ref_at(self, t: float) -> np.ndarray:
        with self._lock:
            pos = int(round((t + LEAD - self._t0) * RATE))
            if pos < 0 or pos >= len(self._buf):
                return np.zeros(FRAME, np.int16)
            seg = self._buf[pos:pos + FRAME]
            return seg if len(seg) == FRAME else np.concatenate([seg, np.zeros(FRAME - len(seg), np.int16)])

    def process(self, mic: np.ndarray, captured_at: float | None = None) -> np.ndarray:
        """Clean one chunk of 16 kHz int16 mic audio. captured_at = when its first sample was recorded."""
        rtc = self._rtc
        t0 = (time.monotonic() - len(mic) / RATE) if captured_at is None else captured_at
        out = np.empty_like(mic)
        for i in range(0, len(mic) - FRAME + 1, FRAME):
            ref = self._ref_at(t0 + i / RATE)
            self.apm.process_reverse_stream(rtc.AudioFrame(ref.tobytes(), RATE, 1, FRAME))
            f = rtc.AudioFrame(mic[i:i + FRAME].tobytes(), RATE, 1, FRAME)
            self.apm.process_stream(f)
            out[i:i + FRAME] = np.frombuffer(bytes(f.data), dtype=np.int16)
        return out


AEC: EchoCanceller | None = None


def get(noise_suppression: bool = True) -> EchoCanceller | None:
    """The shared canceller (None if livekit isn't available)."""
    global AEC
    if AEC is None:
        try:
            AEC = EchoCanceller(noise_suppression=noise_suppression)
        except Exception as e:
            log.warning("echo cancellation unavailable: %s", e)
            AEC = False   # type: ignore[assignment]
    return AEC or None
