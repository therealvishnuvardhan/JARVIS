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
        self._stream = None
        self.reopen_audio()

    def reopen_audio(self) -> None:
        """(Re)open the input stream, e.g. on the new default mic after a headset is plugged in."""
        self._stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                         blocksize=CHUNK, callback=self._callback, device=self.device)
        self._stream.start()

    def close_audio(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None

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

    def unread(self, chunks: list[np.ndarray]) -> None:
        """Put audio back to be read again first (e.g. the start of what the user said while interrupting)."""
        self._back = list(chunks) + getattr(self, "_back", [])

    def read(self, timeout: float = 1.0) -> np.ndarray | None:
        """The next 80 ms chunk, or None if none arrived in time."""
        if getattr(self, "_back", None):
            return self._back.pop(0)
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> None:
        """Throw away buffered audio (for example JARVIS's own voice from the speakers)."""
        self._back = []
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return

    def close(self) -> None:
        self.close_audio()
