"""Double-clap detection from the raw mic signal (no model needed).

A clap is a sharp, broadband spike: loud compared with the room, rising in under 10 ms, rich in
high frequencies, and gone within about 80 ms. Speech rises slowly, is mostly low-frequency and
keeps going, so it rarely passes all four checks. Two claps 0.12-0.9 s apart wake JARVIS.
"""

from __future__ import annotations

import collections

import numpy as np

FRAME = 160                # 10 ms at 16 kHz
FRAME_S = FRAME / 16_000


class ClapDetector:
    def __init__(self, sensitivity: float = 1.0, min_gap: float = 0.12, max_gap: float = 0.9) -> None:
        self.rise = 8.0 / sensitivity     # how much louder than the room a clap must be
        self.min_level = 1500 / sensitivity
        self.min_gap, self.max_gap = min_gap, max_gap
        self.floor = 200.0                # running estimate of room noise (RMS)
        self.history: collections.deque[float] = collections.deque(maxlen=10)  # last 100 ms of RMS
        self.t = 0.0                      # seconds of audio seen
        self.candidate: tuple[float, float, int] | None = None  # (time, peak, frames since onset)
        self.last_clap = -10.0
        self.refractory_until = 0.0

    def reset(self) -> None:
        self.candidate = None
        self.last_clap = -10.0

    def feed(self, chunk: np.ndarray) -> bool:
        """Feed 16 kHz int16 audio. Returns True when a double clap has just finished."""
        x = chunk.astype(np.float32)
        fired = False
        for i in range(0, len(x) - FRAME + 1, FRAME):
            if self._frame(x[i:i + FRAME]):
                fired = True
        return fired

    def _frame(self, f: np.ndarray) -> bool:
        self.t += FRAME_S
        rms = float(np.sqrt(np.mean(f * f)) + 1e-6)
        before = max(self.history) if self.history else rms
        self.history.append(rms)

        if self.candidate is not None:  # watching a possible clap: does it die away fast?
            t0, peak, n = self.candidate
            peak = max(peak, rms)
            n += 1
            self.candidate = (t0, peak, n)
            if n >= 8:  # 80 ms later
                self.candidate = None
                if rms < 0.3 * peak:
                    return self._clap(t0)
            return False

        # Is this frame the start of a clap?
        hf = float(np.sqrt(np.mean(np.diff(f) ** 2)) / rms)  # ~1.4 for broadband noise, ~0.3 for vowels
        if (self.t >= self.refractory_until and rms > self.min_level and rms > self.rise * self.floor
                and rms > 4 * before and hf > 0.6):
            self.candidate = (self.t, rms, 0)
            self.refractory_until = self.t + 0.1
        else:
            # Room noise adapts slowly, and isn't dragged up by loud moments.
            self.floor += (min(rms, self.floor * 3) - self.floor) * 0.01
        return False

    def _clap(self, t0: float) -> bool:
        gap = t0 - self.last_clap
        if self.min_gap <= gap <= self.max_gap:
            self.last_clap = -10.0
            return True
        self.last_clap = t0
        return False
