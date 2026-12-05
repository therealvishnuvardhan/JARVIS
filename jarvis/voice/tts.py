"""JARVIS's voice. Speaks a streamed reply sentence by sentence, so it starts talking almost at once.

Edge-TTS (free, online, natural voices) makes the audio. Without internet it falls back to the
built-in Windows voice. One thread makes the next sentence while another plays the current one.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import re
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd

from jarvis.events import bus

log = logging.getLogger(__name__)

TTS_RATE = 24_000
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|\n+")
_STOP = object()


def clean_for_speech(text: str) -> str:
    """Remove markdown and other things that sound wrong read aloud."""
    text = re.sub(r"```.*?```", " I've put the code on screen. ", text, flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)          # [label](url) -> label
    text = re.sub(r"https?://\S+", "the link on screen", text)
    text = re.sub(r"[*_`#>|]+", "", text)
    text = re.sub("[\U0001F000-\U0001FAFF☀-➿️‍]", "", text)  # emoji aren't spoken
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


def ai_effect(pcm: np.ndarray, rate: int = TTS_RATE) -> np.ndarray:
    """A subtle 'AI system' sheen: two very short echoes (a light metallic chorus) and a low cut for clarity.
    Generic processing, no voice imitation."""
    x = pcm.astype(np.float32)
    if not len(x):
        return pcm
    peak = float(np.abs(x).max()) or 1.0
    y = x.copy()
    for ms, gain in ((11, 0.20), (27, 0.10)):
        d = int(rate * ms / 1000)
        y[d:] += gain * x[:-d]
    from scipy.signal import lfilter
    a = np.exp(-2 * np.pi * 110 / rate)          # one-pole high-pass at ~110 Hz
    hp = lfilter([a, -a], [1, -a], y).astype(np.float32)
    hp *= 0.95 * peak / (float(np.abs(hp).max()) or 1.0)
    return hp.astype(np.int16)


KOKORO_MODEL = Path(__file__).resolve().parents[2] / "data" / "models" / "kokoro-v1.0.onnx"
KOKORO_VOICES = KOKORO_MODEL.with_name("voices-v1.0.bin")
_kokoro = None
_kokoro_lock = threading.Lock()


def kokoro():
    """The local Kokoro voice model (loaded once, shared)."""
    global _kokoro
    with _kokoro_lock:
        if _kokoro is None:
            from kokoro_onnx import Kokoro
            _kokoro = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
        return _kokoro


def kokoro_style(spec: str):
    """'bm_george' or a blend like 'bm_george:0.7,bm_lewis:0.3' -> a voice style for Kokoro."""
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    if len(parts) == 1 and ":" not in parts[0]:
        return parts[0]
    k, total, style = kokoro(), 0.0, None
    for p in parts:
        name, _, w = p.partition(":")
        weight = float(w or 1)
        s = k.get_voice_style(name.strip()) * weight
        style = s if style is None else style + s
        total += weight
    return style / total


class Speaker:
    def __init__(self, voice: str = "en-GB-RyanNeural", rate: str = "+0%", pitch: str = "+0Hz", effect: bool = True,
                 engine: str = "kokoro", kokoro_voice: str = "bm_george", kokoro_speed: float = 1.0) -> None:
        """engine 'kokoro' = local, natural, free (falls back to Edge if the model is missing);
        'edge' = Microsoft's online voices (voice/rate/pitch apply to these)."""
        self.voice, self.rate, self.pitch, self.effect = voice, rate, pitch, effect
        self.engine = engine if engine == "edge" or KOKORO_MODEL.exists() else "edge"
        self.kokoro_voice, self.kokoro_speed = kokoro_voice, kokoro_speed
        self._style = None
        self._buffer = ""
        self._chunk, self._spoke = "", False   # sentences waiting to be spoken together
        import collections
        self.recent: collections.deque[str] = collections.deque(maxlen=4)   # what was just said aloud
        self.playback: collections.deque[tuple[float, float]] = collections.deque(maxlen=200)  # (time, loudness)
        self._text_q: queue.Queue = queue.Queue()
        self._audio_q: queue.Queue = queue.Queue(maxsize=3)
        self._idle = threading.Event()
        self._idle.set()
        self._pending = 0
        self._lock = threading.Lock()
        self._generation = 0  # bumped by stop(), so work already queued is skipped
        self._offline_until = 0.0  # after an Edge-TTS failure, use the Windows voice until then
        threading.Thread(target=self._synth_worker, daemon=True, name="tts-synth").start()
        threading.Thread(target=self._play_worker, daemon=True, name="tts-play").start()

    def close_audio(self) -> None:
        """Close the output stream; the next sentence reopens it on the current default device."""
        s, self._stream = getattr(self, "_stream", None), None
        if s is not None:
            try:
                s.abort()
                s.close()
            except Exception:
                pass

    def reopen_audio(self) -> None:
        pass   # opened lazily on the next sentence

    def level_near(self, t: float) -> float:
        """How loud JARVIS's own voice was around time t (allowing for audio output delay)."""
        return max((r for ts, r in list(self.playback) if t - 0.6 <= ts <= t + 0.05), default=0.0)

    # ------------------------------------------------------------ public

    def feed(self, text: str) -> None:
        """Add streamed reply text. Complete sentences are spoken in natural chunks: the first one straight away
        (so JARVIS starts talking quickly), later ones grouped about two at a time, which gives the voice model
        enough context for fluent, human-sounding intonation instead of one flat sentence after another."""
        self._buffer += text
        parts = _SENTENCE_END.split(self._buffer)
        self._buffer = parts.pop()  # the last part may be an unfinished sentence
        for p in parts:
            self._chunk = f"{self._chunk} {p}".strip()
            if len(self._chunk) >= (25 if not self._spoke else 110):
                self._enqueue(self._chunk)
                self._chunk, self._spoke = "", True

    def flush(self) -> None:
        """Speak whatever is left in the buffer (end of a reply)."""
        rest = f"{self._chunk} {self._buffer}".strip()
        self._chunk, self._buffer, self._spoke = "", "", False
        self._enqueue(rest)

    def say(self, text: str, wait: bool = True) -> None:
        self.flush()
        self._enqueue(text)
        if wait:
            self.wait()

    def wait(self) -> None:
        """Block until everything queued has been spoken. Ctrl+C still works."""
        while not self._idle.wait(0.1):
            pass

    def prepare(self, texts: list[str], out: dict[str, np.ndarray]) -> None:
        """Make audio ahead of time (for instant replies like "Yes, sir?"), all at once.
        Each clip lands in `out` as soon as it's ready; any that fail are skipped (say() covers them)."""
        if self.engine == "kokoro":
            for t in texts:
                try:
                    out[t] = self.synthesize(t)
                except Exception as e:
                    log.warning("couldn't prepare %r: %s", t, e)
            return

        async def one(t: str) -> None:
            try:
                out[t] = await self._edge(t)
            except Exception as e:
                log.warning("couldn't prepare %r: %s", t, e)

        async def all_of_them() -> None:
            await asyncio.gather(*(one(t) for t in texts))

        asyncio.run(all_of_them())

    def play_now(self, audio: np.ndarray, text: str = "") -> None:
        """Play prepared audio (through the same stream as everything else) and wait until it finishes."""
        self.say_prepared(text or " ", {text or " ": audio})
        self.wait()

    def say_prepared(self, text: str, cache: dict[str, np.ndarray]) -> None:
        """Queue a line, using ready-made audio when there is some (no synthesis delay). Doesn't wait."""
        audio = cache.get(text)
        if audio is None:
            self._enqueue(text)
            return
        with self._lock:
            self._pending += 1
            self._idle.clear()
            self._text_q.put((self._generation, text, audio))

    @property
    def speaking(self) -> bool:
        return not self._idle.is_set()

    def stop(self) -> None:
        """Stop talking now and forget anything queued."""
        with self._lock:
            self._generation += 1
            self._buffer, self._chunk, self._spoke = "", "", False
            for q in (self._text_q, self._audio_q):
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
            self._pending = 0
            self._idle.set()
        sd.stop()

    # ------------------------------------------------------------ workers

    def _enqueue(self, text: str) -> None:
        text = clean_for_speech(text)
        if not re.search(r"\w", text):
            return
        with self._lock:
            self._pending += 1
            self._idle.clear()
            self._text_q.put((self._generation, text, None))

    def _done_one(self, gen: int) -> None:
        with self._lock:
            if gen != self._generation:
                return
            self._pending = max(0, self._pending - 1)
            if self._pending == 0:
                self._idle.set()

    def _synth_worker(self) -> None:
        loop = asyncio.new_event_loop()
        while True:
            gen, text, audio = self._text_q.get()
            if gen != self._generation:
                continue
            if audio is None and self.engine == "kokoro":
                try:
                    audio = self.synthesize(text)
                except Exception as e:
                    log.warning("Kokoro failed (%s); using Edge voices", e)
                    self.engine = "edge"
            if audio is None and time.monotonic() >= self._offline_until:
                try:
                    audio = loop.run_until_complete(self._edge(text))
                except Exception as e:
                    log.warning("Edge-TTS failed (%s); using the Windows voice for a minute", e)
                    self._offline_until = time.monotonic() + 60  # don't wait on the network for every sentence
            self._audio_q.put((gen, audio, text))

    def synthesize(self, text: str) -> np.ndarray:
        """Text -> int16 audio at 24 kHz, with the configured engine (blocking)."""
        if self.engine != "kokoro":
            return asyncio.run(self._edge(text))
        if self._style is None:
            self._style = kokoro_style(self.kokoro_voice)
        samples, sr = kokoro().create(text, voice=self._style, speed=self.kokoro_speed, lang="en-gb")
        pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
        if sr != TTS_RATE:
            from scipy.signal import resample_poly
            pcm = resample_poly(pcm.astype(np.float32), TTS_RATE, sr).astype(np.int16)
        return ai_effect(pcm) if self.effect else pcm

    async def _edge(self, text: str) -> np.ndarray:
        import edge_tts
        import miniaudio
        mp3 = bytearray()
        async for chunk in edge_tts.Communicate(text, self.voice, rate=self.rate, pitch=self.pitch).stream():
            if chunk["type"] == "audio":
                mp3 += chunk["data"]
        decoded = miniaudio.decode(bytes(mp3), output_format=miniaudio.SampleFormat.SIGNED16,
                                   nchannels=1, sample_rate=TTS_RATE)
        pcm = np.frombuffer(decoded.samples.tobytes(), dtype=np.int16)
        return ai_effect(pcm) if self.effect else pcm

    def _play_worker(self) -> None:
        """One continuous output stream: sentences flow into each other with a short, natural pause instead of
        stopping and restarting the sound device (which made speech sound choppy). Audio is written in 100 ms
        blocks, so stop() (an interruption) silences it almost at once."""
        from jarvis.voice.audiodev import AUDIO_LOCK
        sapi = None
        self._stream = None
        pause = np.zeros(int(TTS_RATE * 0.11), dtype=np.int16)
        while True:
            gen, audio, text = self._audio_q.get()
            if gen != self._generation:
                continue
            bus.emit("say", text=text)  # the HUD subtitle shows the sentence being spoken right now
            self.recent.append(text)     # so "stop" detection can tell JARVIS's own echo from the user
            try:
                if audio is not None:
                    if audio.dtype != np.int16:   # float audio (-1..1) -> int16
                        audio = np.clip(np.asarray(audio, np.float32) * 32767, -32768, 32767).astype(np.int16)
                    data = np.concatenate([audio, pause])
                    for i in range(0, len(data), TTS_RATE // 10):
                        if gen != self._generation:
                            break
                        block = data[i:i + TTS_RATE // 10]
                        for attempt in range(2):
                            try:
                                with AUDIO_LOCK:   # the device can switch (headphones plugged in) between blocks
                                    if self._stream is None:   # Windows' default output now (never a virtual cable)
                                        from jarvis.voice.audiodev import pick_output
                                        self._stream = sd.OutputStream(samplerate=TTS_RATE, channels=1,
                                                                       dtype="int16", latency="low",
                                                                       device=pick_output())
                                        self._stream.start()
                                    self._stream.write(block)
                                break
                            except Exception as e:
                                if attempt:
                                    raise
                                # A device came or went (e.g. a webcam with a mic was plugged in): reload the
                                # audio system, reopen mic + speaker on the current devices, and try again.
                                log.warning("speaker failed (%s); reloading audio devices", e)
                                from jarvis.voice.audiodev import recover
                                self.close_audio()
                                recover()
                        # how loud JARVIS is right now: lets the listener tell its echo from the user cutting in
                        self.playback.append((time.monotonic(), float(np.sqrt(np.mean(block.astype(np.float32) ** 2)))))
                        from jarvis.voice import aec   # the echo canceller subtracts exactly this from the mic
                        if aec.AEC:
                            # once write() returns, this block sits at the end of the output buffer: it starts
                            # playing about (output latency - its own length) from now
                            try:
                                lat = float(self._stream.latency)
                            except Exception:
                                lat = 0.1
                            aec.AEC.push_reference(block, TTS_RATE,
                                                   time.monotonic() + max(0.0, lat - len(block) / TTS_RATE))
                else:
                    if sapi is None:
                        import pythoncom
                        import win32com.client
                        pythoncom.CoInitialize()
                        sapi = win32com.client.Dispatch("SAPI.SpVoice")
                    sapi.Speak(text)
            except Exception:
                log.exception("playing speech failed")
            finally:
                self._done_one(gen)
