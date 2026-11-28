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
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


class Speaker:
    def __init__(self, voice: str = "en-GB-RyanNeural", rate: str = "+5%") -> None:
        self.voice, self.rate = voice, rate
        self._buffer = ""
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

    # ------------------------------------------------------------ public

    def feed(self, text: str) -> None:
        """Add streamed reply text. Each complete sentence is spoken as soon as it's ready."""
        self._buffer += text
        parts = _SENTENCE_END.split(self._buffer)
        self._buffer = parts.pop()  # the last part may be an unfinished sentence
        for p in parts:
            self._enqueue(p)

    def flush(self) -> None:
        """Speak whatever is left in the buffer."""
        rest, self._buffer = self._buffer, ""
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
        async def one(t: str) -> None:
            try:
                out[t] = await self._edge(t)
            except Exception as e:
                log.warning("couldn't prepare %r: %s", t, e)

        async def all_of_them() -> None:
            await asyncio.gather(*(one(t) for t in texts))

        asyncio.run(all_of_them())

    def play_now(self, audio: np.ndarray, text: str = "") -> None:
        """Play prepared audio and wait until it finishes."""
        if text:
            bus.emit("say", text=text)
        sd.play(audio, TTS_RATE)
        sd.wait()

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
            self._buffer = ""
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
            if audio is None and time.monotonic() >= self._offline_until:
                try:
                    audio = loop.run_until_complete(self._edge(text))
                except Exception as e:
                    log.warning("Edge-TTS failed (%s); using the Windows voice for a minute", e)
                    self._offline_until = time.monotonic() + 60  # don't wait on the network for every sentence
            self._audio_q.put((gen, audio, text))

    async def _edge(self, text: str) -> np.ndarray:
        import edge_tts
        import miniaudio
        mp3 = bytearray()
        async for chunk in edge_tts.Communicate(text, self.voice, rate=self.rate).stream():
            if chunk["type"] == "audio":
                mp3 += chunk["data"]
        decoded = miniaudio.decode(bytes(mp3), output_format=miniaudio.SampleFormat.SIGNED16,
                                   nchannels=1, sample_rate=TTS_RATE)
        return np.frombuffer(decoded.samples.tobytes(), dtype=np.int16)

    def _play_worker(self) -> None:
        sapi = None
        while True:
            gen, audio, text = self._audio_q.get()
            if gen != self._generation:
                continue
            bus.emit("say", text=text)  # the HUD subtitle shows the sentence being spoken right now
            try:
                if audio is not None:
                    sd.play(audio, TTS_RATE)
                    sd.wait()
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
