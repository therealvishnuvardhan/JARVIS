"""The microphone: 16 kHz mono 16-bit audio in 80 ms chunks (what openWakeWord expects).

With echo_cancel on, every chunk first goes through WebRTC echo cancellation + noise suppression (see aec.py), so
JARVIS's own voice from the speakers and steady background noise are removed before anything listens."""

from __future__ import annotations

import logging
import queue
import threading

import numpy as np
import sounddevice as sd

log = logging.getLogger(__name__)
SAMPLE_RATE = 16_000
CHUNK = 1280  # 80 ms


class Microphone:
    def __init__(self, gain: float = 1.0, device: int | str | None = None, echo_cancel: bool = False) -> None:
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=500)  # ~40 s of audio at most
        self._raw: queue.Queue[tuple[np.ndarray, bool]] = queue.Queue(maxsize=500)
        self.paused = False
        self.gain = gain  # software boost for quiet laptop mics
        self.device = device
        self.on_level = None  # optional callback(rms 0-1)
        self.tap = None       # optional callback(raw_chunk, captured_at) for diagnostics
        self.aec = None
        if echo_cancel:
            from jarvis.voice import aec
            self.aec = aec.get()
            if self.aec:
                log.info("microphone: echo cancellation + noise suppression on")
        self._stream = None
        threading.Thread(target=self._worker, daemon=True, name="mic-dsp").start()
        self.reopen_audio()

    def reopen_audio(self) -> None:
        """(Re)open the input stream, e.g. on the new default mic after a headset is plugged in."""
        device = self.device
        if device is None:   # follow Windows, but never listen through a virtual cable
            from jarvis.voice.audiodev import pick_input
            device = pick_input()
        self._stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                         blocksize=CHUNK, callback=self._callback, device=device)
        self._stream.start()

    def close_audio(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None

    def _callback(self, data, frames, time_info, status) -> None:  # runs on the audio thread: keep it light
        import time
        try:   # stamp when this chunk was recorded (it ends now), so echo cancellation can line it up
            self._raw.put_nowait((np.frombuffer(data, dtype=np.int16).copy(), self.paused,
                                  time.monotonic() - frames / SAMPLE_RATE))
        except queue.Full:
            pass

    def _worker(self) -> None:
        while True:
            chunk, paused, captured_at = self._raw.get()
            if self.tap is not None:   # diagnostics: see the raw audio with its timestamp
                self.tap(chunk, captured_at)
            if self.aec is not None:
                try:   # always process (even when paused) so the canceller stays in step with JARVIS's voice
                    chunk = self.aec.process(chunk, captured_at)
                except Exception:
                    log.exception("echo cancellation failed; carrying on without it")
                    self.aec = None
            if paused or self.paused:
                continue
            if self.gain != 1.0:
                chunk = np.clip(chunk.astype(np.float32) * self.gain, -32768, 32767).astype(np.int16)
            if self.on_level:  # live level for the HUD (every 80 ms)
                self.on_level(float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) / 32768.0)
            try:
                self._q.put_nowait(chunk)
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
