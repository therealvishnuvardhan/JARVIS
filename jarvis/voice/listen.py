"""Wake word detection and recording one spoken request (start and end found with Silero VAD)."""

from __future__ import annotations

import collections
import time

import numpy as np

from jarvis.voice.mic import CHUNK, SAMPLE_RATE, Microphone

CHUNK_SECONDS = CHUNK / SAMPLE_RATE


class WakeWord:
    def __init__(self, threshold: float = 0.5) -> None:
        from openwakeword.model import Model
        self.threshold = threshold
        self.model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")

    def score(self, chunk: np.ndarray) -> float:
        return max(self.model.predict(chunk).values())

    def reset(self) -> None:
        self.model.reset()


class Recorder:
    """Records from when the user starts talking until they pause."""

    def __init__(self, speech_threshold: float = 0.5, end_silence: float = 0.9, max_seconds: float = 20.0):
        from openwakeword.vad import VAD
        self.vad = VAD()
        self.speech_threshold = speech_threshold
        self.end_silence = end_silence
        self.max_seconds = max_seconds

    def record(self, mic: Microphone, start_timeout: float = 5.0, interrupt=None) -> np.ndarray | None:
        """Float32 audio of one utterance, or None if nobody spoke within start_timeout seconds (or interrupt()
        turned true before they started, e.g. the user tapped a choice on the HUD)."""
        self.vad.reset_states()
        preroll: collections.deque[np.ndarray] = collections.deque(maxlen=4)  # keep 0.3 s before speech
        frames: list[np.ndarray] = []
        started, silence, waited, spoken = False, 0.0, 0.0, 0.0
        deadline = time.monotonic() + start_timeout + self.max_seconds + 5

        while time.monotonic() < deadline:
            chunk = mic.read()
            if chunk is None:
                continue
            is_speech = self.vad.predict(chunk, frame_size=640) >= self.speech_threshold
            if not started and interrupt is not None and interrupt():
                return None
            if not started:
                preroll.append(chunk)
                if is_speech:
                    started = True
                    frames.extend(preroll)
                else:
                    waited += CHUNK_SECONDS
                    if waited >= start_timeout:
                        return None
                continue
            frames.append(chunk)
            spoken += CHUNK_SECONDS
            silence = 0.0 if is_speech else silence + CHUNK_SECONDS
            if silence >= self.end_silence or spoken >= self.max_seconds:
                break

        if not frames:
            return None
        return np.concatenate(frames).astype(np.float32) / 32768.0
