"""The microphone: 16 kHz mono 16-bit audio in 80 ms chunks (what openWakeWord expects)."""

from __future__ import annotations

import queue

import numpy as np
import sounddevice as sd

SAMPLE_RATE = 16_000
CHUNK = 1280  # 80 ms


class Microphone:
    def __init__(self, gain: float = 1.0, device: int | str | None = None) -> None:
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=500)  # ~40 s of audio at most
        self.paused = False
        self.gain = gain  # software boost for quiet laptop mics
        self.device = device
        self.on_level = None  # optional callback(rms 0-1)
        self._stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                         blocksize=CHUNK, callback=self._callback, device=device)
        self._stream.start()

    def _callback(self, data, frames, time_info, status) -> None:  # runs on the audio thread
        if self.paused:
            return
        chunk = np.frombuffer(data, dtype=np.int16)
        if self.gain != 1.0:
            chunk = np.clip(chunk.astype(np.float32) * self.gain, -32768, 32767).astype(np.int16)
        if self.on_level:  # live level for the HUD (every 80 ms)
            self.on_level(float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) / 32768.0)
        try:
            self._q.put_nowait(chunk.copy())
        except queue.Full:
            pass

    def read(self, timeout: float = 1.0) -> np.ndarray | None:
        """The next 80 ms chunk, or None if none arrived in time."""
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> None:
        """Throw away buffered audio (for example JARVIS's own voice from the speakers)."""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return

    def close(self) -> None:
        self._stream.stop()
        self._stream.close()
