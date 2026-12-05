"""The voice loop: wait for "Hey JARVIS", listen, think, speak, then listen for a follow-up.

After a reply, JARVIS keeps listening for a few seconds, so you can carry on talking without
saying "Hey JARVIS" again. Silence (or "that's all") sends it back to waiting for the wake word.
"""

from __future__ import annotations

import collections
import logging
import os
import queue
import random
import re
import threading
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
from rich.console import Console

from jarvis.config import Config
from jarvis.events import bus
from jarvis.voice import sounds
from jarvis.voice.clap import ClapDetector
from jarvis.voice.listen import CHUNK_SECONDS, Recorder, WakeWord
from jarvis.voice.mic import Microphone
from jarvis.voice.stt import Transcriber
from jarvis.voice.tts import Speaker
from jarvis.voice.voiceid import Match, VoiceID

log = logging.getLogger(__name__)

YES = re.compile(r"\b(yes|yeah|yep|yup|sure|go ahead|do it|proceed|confirm(ed)?|affirmative|ok(ay)?|please do)\b", re.I)
NO = re.compile(r"\b(no|nope|don't|do not|cancel|stop|wait|negative|abort)\b", re.I)
DISMISS = re.compile(r"^\W*(that'?s all|that is all|thanks?,? that'?s it|go to sleep|goodbye|good night|"
                     r"never ?mind|nothing|stop listening|dismissed)\b", re.I)
# How Whisper may spell "Jarvis" in different accents.
_NAMES = r"(jarvis|jarvis's|jervis|jarves|jarvish|javis|jaris|charvis)"
WAKE_NAME = re.compile(rf"\b{_NAMES}\b", re.I)
WAKE_ECHO = re.compile(rf"^\W*(hey|hi|okay|ok)?\W*{_NAMES}\b\W*", re.I)
WAKE_BURST_MAX = 8.0  # seconds: longer speech is someone talking, not a wake-up
# "JARVIS, shut down" (the whole request): power down to dormant. Not "shut down the laptop" (that's a tool).
SHUTDOWN = re.compile(r"^\W*(?:ok(?:ay)?\W+)?(?:jarvis\W*)?(?:please\W+)?(?:shut\s*(?:yourself\s*)?down|power\s*down|"
                      r"go\s*offline|deactivate|turn\s*(?:yourself\s*)?off)(?:\W+(?:jarvis|now|please))*\W*$", re.I)


def _sounds_like_jarvis(word: str) -> bool:
    """Whisper mishears the name: "Jarvous", "Jarviss", "Jervis", "Chavis", "Dharvis"... all count."""
    import difflib
    w = re.sub(r"[^a-z]", "", word.lower())
    if len(w) < 4 or w in ("jars", "java", "jarvisian", "service", "nervous", "travis", "harvest"):
        return w in ("jarvis",)
    if w[0] not in "jgcdyz":
        return False
    return difflib.SequenceMatcher(None, w, "jarvis").ratio() >= 0.72 or \
        difflib.SequenceMatcher(None, w, "jarvish").ratio() >= 0.8


def normalize_name(text: str) -> str:
    """Replace misheard versions of "Jarvis" with "Jarvis", so every command phrase matches."""
    return re.sub(r"[A-Za-z']+", lambda m: "Jarvis" if _sounds_like_jarvis(m.group(0)) else m.group(0), text)


def wake_remainder(text: str) -> str | None:
    """If the text calls JARVIS, return what was said after the name ('' for just the name), else None."""
    m = WAKE_NAME.search(text)
    if not m:
        return None
    return text[m.end():].strip(" ,.!?-").strip()


_NAME_RE = re.compile(r"\bjarvis\b", re.I)


def wants_shutdown(text: str) -> bool:
    """'Power down' / 'JARVIS, shut down', also as the last sentence of something longer
    ("My time is up. Power down.")."""
    return any(SHUTDOWN.match(s) for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s)


STOP_ONLY = re.compile(r"\W*(ok(ay)?\W+)?(stop|wait|hold on|enough|shut up|be quiet|quiet|pause|cancel|never ?mind|"
                       r"jarvis)(\W+(stop|please|now|jarvis))*\W*", re.I)
STOP_WORDS = re.compile(r"\b(stop|wait|hold on|enough|shut up|be quiet|quiet|pause|cancel|never ?mind|jarvis)\b", re.I)


def _words(text: str) -> list[str]:
    """Lower-case words without contractions ("mode's" -> "mode", "it's" -> "it")."""
    return [re.sub(r"'(s|re|ll|ve|d|m|t)$", "", w).strip("'") for w in re.findall(r"[a-z']+", text.lower())]


def _same_word(a: str, b: str) -> bool:
    import difflib
    return a == b or (len(a) > 3 and len(b) > 3 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8)


def is_echo(heard: str, recent: "collections.deque[str] | list[str]") -> bool:
    """Is this just JARVIS's own sentence coming back through the mic? An echo repeats JARVIS's words IN ORDER
    (allowing for Whisper mishearing one, "Stark" -> "Start", and contractions, "mode's" -> "mode is"). A reply
    that merely shares a few words ("Yes, go ahead and call" after "...Shall I go ahead?") is not an echo, and
    neither is a short "no"."""
    words = [w for w in _words(heard) if w]
    if len(words) < 2:
        return False
    best = 0
    for said_text in [" ".join(list(recent)[-2:])] + list(recent)[-3:]:
        said = [w for w in _words(said_text) if w]
        if not said:
            continue
        # longest run of heard words found in order in what JARVIS said (fuzzy word match)
        prev = [0] * (len(said) + 1)
        for w in words:
            cur = [0] * (len(said) + 1)
            for j, s in enumerate(said, 1):
                cur[j] = prev[j - 1] + 1 if _same_word(w, s) else max(prev[j], cur[j - 1])
            prev = cur
        best = max(best, prev[-1])
    return best >= 2 and best / len(words) >= 0.75


def strip_echo(heard: str, recent: "collections.deque[str] | list[str]") -> str:
    """Drop leading sentences that are JARVIS's own words coming back ("Stark mode's off, boss. Open YouTube"
    -> "Open YouTube"). Returns '' if it was all echo."""
    parts = [p for p in re.split(r"(?<=[.!?])\s+", heard.strip()) if p]
    while parts and is_echo(parts[0], recent):
        parts.pop(0)
    return " ".join(parts).strip(" ,.!?-")


def user_said_stop(heard: str, recent: "collections.deque[str] | list[str]") -> bool:
    """True if the transcript contains a stop word that JARVIS itself didn't just say. The mic usually hears
    JARVIS's voice and the user's together, so the rest of the transcript may well be JARVIS's own words."""
    said = " ".join(recent).lower()
    return any(m.group(0).lower() not in said for m in STOP_WORDS.finditer(heard))


def make_voice_id(v: dict) -> "VoiceID":
    """Voice ID with the best model the owner is enrolled for (CAM++ once re-enrolled, the old one until then)."""
    vid = VoiceID(None, float(v.get("voice_id_margin", 0.02)), str(v.get("voice_id_method", "raw")),
                  str(v.get("voice_id_model", "campplus")))
    if vid.model == "wespeaker":   # old model: keep the hand-tuned settings from config.yaml
        vid._fixed_threshold = vid.threshold = float(v["voice_id_threshold"])
    log.info("voice ID: model %s, threshold %.2f%s", vid.model, vid.threshold,
             " (re-enroll for the better model: python -m jarvis --enroll YourName)" if vid.needs_reenroll else "")
    return vid


class BargeIn:
    """Listens while JARVIS is talking, so you can cut in: say "stop", "wait", "hold on" or "Jarvis" (or the
    wake word). Short bursts are transcribed; JARVIS's own sentences coming back through the mic are recognised
    (it knows what it just said) and ignored. Anything you add ("stop, open Chrome") becomes the next request."""

    def __init__(self, voice: "Voice", cancel: Callable[[], None]) -> None:
        self.voice, self.cancel = voice, cancel
        self.triggered = False
        self.heard = ""   # what the user said to interrupt ("stop, open Chrome")
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="barge-in")

    def start(self) -> "BargeIn":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)

    def _fire(self, why: str) -> None:
        log.info("interrupted by the user (%s)", why)
        self.triggered = True
        self.voice.speaker.stop()
        self.cancel()

    def _run(self) -> None:
        from openwakeword.vad import VAD
        v = self.voice
        vad = VAD()
        v.wake.reset()
        v.mic.drain()
        # Rolling check: every ~0.5 s, transcribe the last ~1.4 s whenever there's speech, and stop if it holds a
        # stop word JARVIS didn't just say itself. Overlapping windows give a short "stop" several chances to be
        # heard, even mixed in with JARVIS's own voice from the speakers.
        ring: collections.deque[np.ndarray] = collections.deque(maxlen=18)   # ~1.44 s
        since, speech_left = 0, 0
        while not self._stop.is_set():
            chunk = v.mic.read(timeout=0.2)
            if chunk is None or v.mic.paused:
                continue
            ring.append(chunk)
            from jarvis import phonecall
            on_call = phonecall.ACTIVE.is_set()   # on an AI phone call: only "cut the call" matters
            if not on_call and v.wake.score(chunk) >= v.wake.threshold:
                return self._fire("wake word")
            if vad.predict(chunk, frame_size=640) >= 0.5:
                speech_left = 8          # keep checking ~0.6 s past the last speech
            else:
                speech_left -= 1
            since += 1
            if since < 6 or speech_left <= 0 or len(ring) < 6:
                continue
            since = 0
            audio = np.concatenate(list(ring)).astype(np.float32) / 32768.0
            if on_call:   # share Whisper with the call: skip this check if the call is using it right now
                if not phonecall.STT_LOCK.acquire(blocking=False):
                    continue
                try:
                    heard = normalize_name(v.stt.transcribe(audio)).strip()
                finally:
                    phonecall.STT_LOCK.release()
            else:
                heard = normalize_name(v.stt.transcribe(audio)).strip()
            if heard:
                log.debug("barge-in heard %r", heard)
            if on_call:
                if heard and phonecall.CALL_STOP.search(heard) and not phonecall.ABORT.is_set():
                    log.info("user asked to cut the call (%r)", heard)
                    phonecall.ABORT.set()
                    ring.clear()
                continue
            if heard and user_said_stop(heard, list(v.speaker.recent)):
                if v.vid and v.vid.enabled:   # only the owner's (or a known person's) "stop" counts
                    m = v.vid.identify(audio)
                    # lenient: JARVIS's leftover echo in the same window drags a real match down a little
                    if m.checked and m.name is None and m.score < v.vid.threshold - 0.05:
                        log.info("ignored %r: not your voice (match %.2f)", heard, m.score)
                        ring.clear()
                        continue
                self.heard = heard
                return self._fire(f"said {heard!r}")


CORRECTION = re.compile(r"\b(not|isn'?t|wrong|different|instead|actually|i said|i meant|meant|other one|rather)\b",
                        re.I)


def answer_kind(text: str) -> str:
    """'yes', 'no', 'other' (a correction or new instruction, e.g. "no, it's Papai, not Popeye") or '' (nothing)."""
    t = (text or "").strip()
    if not t:
        return ""
    words = re.findall(r"[\w']+", t)
    if CORRECTION.search(t) or (len(words) > 5 and not re.match(r"^\W*(yes|yeah|yep|sure|ok(ay)?)\b", t, re.I)):
        return "other"
    if NO.search(t):
        return "no" if len(words) <= 3 else "other"
    if YES.search(t):
        return "yes"
    return "other"


def is_yes(text: str) -> bool:
    return answer_kind(text) == "yes"


@dataclass
class Voice:
    """Everything that hears and speaks. Built once at start-up (loading Whisper takes a few seconds)."""
    cfg: Config
    console: Console
    mic: Microphone = field(init=False)
    wake: WakeWord = field(init=False)
    recorder: Recorder = field(init=False)
    stt: Transcriber = field(init=False)
    speaker: Speaker = field(init=False)

    def __post_init__(self) -> None:
        v = self.cfg.voice
        with self.console.status("[cyan]Loading speech recognition (first run downloads the model)…[/]"):
            self.stt = Transcriber(v["stt_model"], v["stt_device"], v["stt_cpu_model"])
            from jarvis.voice.stt import contact_prompt
            self.stt.prompt = contact_prompt()   # helps spell your contacts' names
        self.wake = WakeWord(v["wake_threshold"])
        self.recorder = Recorder(end_silence=v["end_silence"], max_seconds=v["max_request_seconds"])
        self.speaker = Speaker(v["tts_voice"], v["tts_rate"], v["tts_pitch"], bool(v["tts_effect"]), v["tts_engine"], v["kokoro_voice"], float(v["kokoro_speed"]))
        self.mic = Microphone(gain=float(v["mic_gain"]), device=v["mic_device"],
                              echo_cancel=bool(v.get("echo_cancel", True)))
        if v["mic_device"] is None:   # follow Windows: plug in headphones and JARVIS talks/listens through them
            from jarvis.voice.audiodev import DeviceWatcher

            def changed() -> None:
                self._echo_ratios = None   # the echo level is different on the new device: relearn it
                self.wake.reset()
            DeviceWatcher([self.speaker, self.mic], on_change=changed)
        self.clap = ClapDetector(float(v["clap_sensitivity"])) if v["clap_wake"] else None
        self.vid = make_voice_id(v) if v["voice_id"] else None
        self._manual = threading.Event()            # set by the hotkey or a click on the HUD
        self.alerts: queue.Queue[dict] = queue.Queue()  # proactive alerts (error watcher, sentinel)
        self._manual_source = ""
        self.woke_by = ""                           # "wake word" | "name" | "clap" | "hotkey" | "hud"
        self.wake_audio: np.ndarray | None = None   # the speech that woke JARVIS (for voice ID)
        self.last_audio: np.ndarray | None = None   # the last thing hear() recorded
        self.muted = False                          # tray "pause listening": ignore the mic entirely
        self.quitting = False                       # set by the tray's Quit, so Ctrl+C-style interrupts exit
        self.dormant = True                         # powered down: the next wake plays the full start-up
        self.confirming = False                     # waiting for a spoken yes/no: no filler lines meanwhile
        self.last_gap = None                        # seconds between JARVIS finishing and the user starting
        self.last_reply = ""                        # what the user said instead of yes/no to a confirmation
        self.was_injected = False                   # the last hear() result came from the HUD, not the mic
        self.injected: queue.Queue[str] = queue.Queue()   # requests from the HUD (e.g. tapping a contact)
        # Short lines are made in the background at start-up, so they play instantly when needed.
        self._clips: dict[str, np.ndarray] = {}
        self._greeted_on = ""                       # date of the last full greeting
        self._last_progress = 0.0
        threading.Thread(target=self.speaker.prepare, args=(self._greeting_texts() + list(self._progress_lines().values()),
                                                            self._clips), daemon=True, name="prepare-clips").start()

    def refresh(self) -> None:
        """Settings changed (voice, speed, name...): apply them and remake the ready-made lines."""
        v, sp = self.cfg.voice, self.speaker
        sp.kokoro_voice, sp.kokoro_speed, sp.effect, sp._style = v["kokoro_voice"], float(v["kokoro_speed"]), bool(v["tts_effect"]), None
        if self.vid and self.vid.model == "wespeaker":   # the newer model uses its enrollment-calibrated threshold
            self.vid.threshold = float(v["voice_id_threshold"])
        self._clips.clear()
        threading.Thread(target=self.speaker.prepare, args=(self._greeting_texts() + list(self._progress_lines().values()),
                                                            self._clips), daemon=True).start()

    def trigger(self, source: str) -> None:
        """Wake JARVIS without speaking (hotkey, HUD click, tray)."""
        self._manual_source = source
        self._manual.set()

    # ------------------------------------------------------------ what JARVIS says on its own

    def _greeting_texts(self) -> list[str]:
        n, t = self.cfg.address, self.cfg.user_title
        return [f"Morning, {n}! What are we up to today?", f"Hey {n}, good afternoon. What's up?",
                f"Evening, {n}. What can I do for you?"] + \
               [f"Yes, {n}?", f"Hey, I'm here.", f"What's up, {n}?", f"At your service, {t}.", f"Go for it."] + \
               [f"Good {p}, {n}! All systems online. Good to see you." for p in ("morning", "afternoon", "evening")] + \
               [f"Powering down. Shout if you need me, {n}."]

    def _progress_lines(self) -> dict[str, str]:
        n = self.cfg.address
        return {
            "plan": "Ooh, fun one. Let me plan that out.",
            "code": "Okay, let me dig into the code.",
            "write": "On it. Drafting that now.",
            "think": "Hmm, give me a sec to think that through.",
            "start_project": "Setting up the project.",
            "check_project": "Running the checks.",
            "run_command": "Running it now.",
            "watch_project": "Starting the watcher.",
            "still": f"Still on it, {n}. Nearly there.",
        }

    def startup_line(self) -> str:
        hour = datetime.now().hour
        part = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"
        return f"Good {part}, {self.cfg.address}! All systems online. Good to see you."

    def acknowledge(self, booting: bool = False) -> bool:
        """Answer the wake word out loud: the start-up line after a power-down, a full greeting on the first
        wake of the day, then short ones. Returns True on the first wake of the day."""
        texts = self._greeting_texts()
        today = datetime.now().strftime("%Y-%m-%d")
        first_today = self._greeted_on != today
        if booting:
            text = self.startup_line()
            self._greeted_on = today
        elif self._greeted_on != today:
            hour = datetime.now().hour
            text = texts[0 if hour < 12 else 1 if hour < 17 else 2]
            self._greeted_on = today
        else:
            text = random.choice(texts[3:8])  # the short ones
        self.console.print(f"[bold cyan]{self.cfg.assistant_name}[/] {text}")
        self.mic.paused = True  # don't hear ourselves (or the tail of "Jarvis")
        try:
            audio = self._clips.get(text)
            if audio is not None:
                self.speaker.play_now(audio, text)
            else:
                self.speaker.say(text)
        finally:
            self.mic.paused = False
        return first_today

    def progress(self, kind: str, hud_text: str = "") -> None:
        """Say a short "working on it" line during a slow task (at most one every few seconds)."""
        line = self._progress_lines().get(kind)
        bus.emit("progress", text=hud_text or (line or "").rstrip("."))
        if not line or time.monotonic() - self._last_progress < 6:
            return
        self._last_progress = time.monotonic()
        self.speaker.say_prepared(line, self._clips)

    def wait_for_wake(self, monitor: Callable[[int, float, str | None], None] | None = None) -> str:
        """Block until JARVIS is called. Returns anything said after the name in the same breath
        ("Jarvis, open Chrome" -> "open Chrome"), or '' if it was just the wake word.

        Two detectors run side by side: openWakeWord (instant, but tuned to American voices) and
        Whisper on each short burst of speech (works with any accent; ~0.3 s on the GPU).
        monitor(level, wake_score, heard_text) is called for --mic-test.
        """
        vad = self.recorder.vad
        self.wake.reset()
        if self.clap:
            self.clap.reset()
        vad.reset_states()
        self.mic.drain()
        self._manual.clear()
        preroll: collections.deque[np.ndarray] = collections.deque(maxlen=4)
        recent: collections.deque[np.ndarray] = collections.deque(maxlen=25)  # last 2 s, for voice ID
        burst: list[np.ndarray] = []
        silence = 0.0

        while True:
            if self._manual.is_set():
                self._manual.clear()
                log.info("woke by %s", self._manual_source)
                self.woke_by, self.wake_audio = self._manual_source, None
                return ""
            if not self.alerts.empty():  # something to tell the user (the caller takes it off the queue)
                self.woke_by, self.wake_audio = "alert", None
                return ""
            chunk = self.mic.read(timeout=0.2)
            if chunk is None or self.muted:
                continue
            recent.append(chunk)
            score = self.wake.score(chunk)
            if monitor:
                monitor(int(np.abs(chunk.astype(np.int32)).max()), score, None)
            if score >= self.wake.threshold:
                self.wake.reset()
                log.info("woke by wake word (score %.2f)", score)
                self.woke_by, self.wake_audio = "wake word", np.concatenate(recent).astype(np.float32) / 32768.0
                return ""
            if self.clap and self.clap.feed(chunk):
                log.info("woke by double clap")
                self.woke_by, self.wake_audio = "clap", None
                return ""

            is_speech = vad.predict(chunk, frame_size=640) >= 0.5
            if not burst:
                preroll.append(chunk)
                if is_speech:
                    burst, silence = list(preroll), 0.0
                continue
            burst.append(chunk)
            silence = 0.0 if is_speech else silence + CHUNK_SECONDS
            if silence < 0.5 and len(burst) * CHUNK_SECONDS < WAKE_BURST_MAX:
                continue

            # A burst of speech just ended: did it call JARVIS? The mic keeps recording meanwhile,
            # so a request said straight after the name isn't lost.
            audio = np.concatenate(burst).astype(np.float32) / 32768.0
            burst, silence = [], 0.0
            preroll.clear()
            text = normalize_name(self.stt.transcribe(audio))
            log.info("wake check heard %r (%.1fs)", text, len(audio) / 16000)
            if monitor:
                monitor(0, 0.0, text)
            rest = wake_remainder(text)
            if rest is not None:
                self.wake.reset()
                log.info("woke by name, request=%r", rest)
                self.woke_by, self.wake_audio = "name", audio
                return rest
            vad.reset_states()

    def speech_ended_at(self) -> float:
        """When JARVIS's voice actually stops coming out of the speakers (monotonic time; 0 if it hasn't spoken).
        The last 100 ms block is handed to the sound card before it's heard, plus the card's own delay."""
        last = max((ts for ts, _ in list(getattr(self.speaker, "playback", []))), default=0.0)
        return last + 0.1 + 0.15 if last else 0.0

    def settle(self) -> None:
        """Before listening: let JARVIS's last words finish playing and the room echo die away, then throw away
        everything the mic picked up meanwhile, so we never 'hear' our own answer."""
        wait = self.speech_ended_at() + 0.35 - time.monotonic()
        if wait > 0:
            time.sleep(min(wait, 1.5))
        self.mic.drain()

    def hear(self, start_timeout: float, fresh: bool = True, answer: bool = False) -> str:
        """Listen for one utterance and return its text ('' if nothing was said).
        fresh=False keeps audio already buffered (speech that started right after the wake word)."""
        if fresh:
            self.settle()
        self.last_audio = None
        self.last_gap = None
        deadline = time.monotonic() + start_timeout
        self.was_injected = False
        for _ in range(3):  # retry if all we caught was the tail of "Hey Jarvis" or our own echo
            remaining = deadline - time.monotonic()
            if remaining <= 0.3:
                return ""
            if not self.injected.empty():   # a choice made on the HUD (tapped a contact)
                self.was_injected = True
                return self.injected.get_nowait()
            audio = self.recorder.record(self.mic, remaining, interrupt=lambda: not self.injected.empty())
            if audio is None and not self.injected.empty():
                self.was_injected = True
                return self.injected.get_nowait()
            if audio is None:
                log.info("hear: no speech within %.0fs", start_timeout)
                return ""
            self.last_audio = audio
            raw = normalize_name(self.stt.transcribe(audio, careful=True))
            text = WAKE_ECHO.sub("", raw).strip(" ,.!?-")
            log.info("hear: %r (%.1fs of audio)", raw, len(audio) / 16000)
            # Our own voice coming back: it starts right after JARVIS stops and repeats JARVIS's words.
            onset = time.monotonic() - len(audio) / 16000 - float(self.cfg.voice.get("end_silence", 0.7))
            ended = self.speech_ended_at()
            self.last_gap = (onset - ended) if ended else None   # how soon after JARVIS spoke this started
            if text and answer and ended and onset - ended < 1.5:
                # answering a yes/no: only a near-word-for-word repeat of the question is our own voice
                # ("Yes, go ahead and call" is the user; "Shall I go ahead?" coming back is not)
                last = list(self.speaker.recent)[-1:] or [""]
                ws = _words(text)
                if len(ws) >= 3 and is_echo(text, last) and not YES.match(text.strip()) and not NO.match(text.strip()):
                    log.info("hear: ignored our own question coming back %r", text)
                    self.last_audio = None
                    continue
                return text
            if text and ended and onset - ended < 1.5:
                kept = strip_echo(text, list(self.speaker.recent))
                if kept != text.strip(" ,.!?-"):
                    log.info("hear: dropped our own echo from %r -> %r", text, kept)
                if not kept:
                    self.last_audio = None
                    continue
                text = kept
            if text or not raw:
                return text
        return ""

    def say(self, text: str) -> None:
        self.mic.paused = True  # don't hear ourselves
        try:
            self.speaker.say(text)
        finally:
            self.mic.paused = False

    def inject(self, text: str) -> None:
        """Treat text as if the user had just said it (from the HUD). Wakes JARVIS if it's asleep."""
        self.injected.put(text)
        self.trigger("hud")

    def finish_speaking(self, barge: "BargeIn | None" = None) -> None:
        """Wait until JARVIS has finished talking. With a BargeIn listener the mic stays live, so the user
        can interrupt; without one, the mic is paused so JARVIS doesn't hear itself."""
        self.speaker.flush()
        if barge is not None:
            while self.speaker.speaking and not barge.triggered:
                time.sleep(0.05)
            return
        self.mic.paused = True
        try:
            self.speaker.wait()
        finally:
            self.mic.paused = False

    def confirm(self, action: str) -> bool:
        """Spoken yes/no for actions that need permission. JARVIS stays quiet while waiting (no "still working"
        lines), ignores its own voice, and asks again once if it didn't catch a clear yes or no."""
        self.confirming = True
        try:
            self.finish_speaking()
            self.console.print(f"\n[bold yellow]  ⚠  Permission needed:[/] {action}. [dim](say yes or no)[/]")
            bus.emit("confirm", text=action)   # the HUD shows the question with YES / NO buttons
            for attempt in range(3):
                if attempt < 2:
                    self.say(f"{action}. Shall I go ahead?" if attempt == 0 else "Sorry, was that a yes or a no?")
                bus.emit("state", value="listening")
                answer = self.hear(start_timeout=9, answer=True)
                self.console.print(f"[bold green]  You ›[/] {answer or '(no answer)'}")
                if (self.vid and self.vid.enabled and self.last_audio is not None and answer
                        and not self.was_injected):
                    m = self.vid.identify(self.last_audio)
                    if m.checked and (m.name is None or m.role == "guest"):  # a short "yes" can't be checked
                        # background noise (a video), someone else talking, or a stranger: not an answer
                        self.console.print(f"[dim]  (that wasn't your voice, match {m.score:.2f}; still waiting)[/]")
                        continue
                kind = answer_kind(answer)
                self.last_reply = "" if kind in ("yes", "") else answer
                if kind == "yes":
                    return True
                if kind == "no":
                    return False
                if kind == "other":   # a correction ("it's Papai, not Popeye"): hand it back to the brain
                    return False
            self.say("No worries, I'll leave it.")
            return False
        finally:
            self.confirming = False
            bus.emit("confirm_close")

    def identify(self, audio: np.ndarray | None) -> Match | None:
        """Who is talking? None when voice ID is off or nobody is enrolled yet."""
        if not self.vid or not self.vid.enabled or audio is None:
            return None
        m = self.vid.identify(audio)
        log.info("voice id: %s (%s) score %.2f checked=%s", m.name, m.role, m.score, m.checked)
        return m


def mic_test(console: Console, voice: Voice) -> None:
    """Live mic level + wake detection, to check the mic and tune mic_gain / wake_threshold."""
    import sounddevice as sd
    console.print(f"[bold]Mic:[/] {sd.query_devices(voice.mic.device, 'input')['name']}  "
                  f"[dim](gain x{voice.mic.gain})[/]")
    console.print("Say [bold]'Hey Jarvis'[/] a few times, clap twice, then say a normal sentence. "
                  "Ctrl+C to stop.\n")
    peak = {"level": 0, "score": 0.0, "n": 0, "max_level": 0}

    def monitor(level: int, score: float, heard: str | None) -> None:
        if heard is not None:
            console.print(f"\n  [cyan]heard:[/] {heard or '(nothing clear)'}")
            return
        peak["level"] = max(peak["level"], level)
        peak["max_level"] = max(peak["max_level"], level)
        peak["score"] = max(peak["score"], score)
        peak["n"] += 1
        if peak["n"] % 6 == 0:  # about twice a second
            pct = peak["level"] / 327.67
            bar = "█" * int(pct / 2.5)
            colour = "red" if pct < 15 else "green" if pct < 90 else "yellow"
            console.print(f"\r  level [{colour}]{bar:<40}[/] {pct:3.0f}%   wake {peak['score']:.2f}   ", end="")
            peak["level"], peak["score"] = 0, 0.0

    try:
        while True:
            rest = voice.wait_for_wake(monitor)
            console.print(f"\n  [bold green]✓ WAKE DETECTED[/] by {voice.woke_by}"
                          + (f" + request: {rest}" if rest else ""))
            m = voice.identify(voice.wake_audio)
            if m and m.checked:
                console.print(f"  voice: {m.name or 'NOT RECOGNISED'}" + (f" ({m.role})" if m.role else "")
                              + f", match {m.score:.2f} (needs {voice.vid.threshold:.2f}), like other voices "
                              f"{voice.vid.last_others:.2f} (must be {voice.vid.margin:.2f} lower)")
            sounds.play(sounds.WAKE)
    except KeyboardInterrupt:
        pass
    voice.mic.close()
    loudest = peak["max_level"] / 327.67
    console.print(f"\n\nLoudest: {loudest:.0f}% of full scale.")
    if loudest < 30:
        suggestion = min(8.0, round(voice.mic.gain * 50 / max(loudest, 1), 1))
        console.print(f"[yellow]Your mic is quiet.[/] Set [bold]mic_gain: {suggestion}[/] under voice: in config.yaml, "
                      "or raise the level in Windows: Settings > System > Sound > your microphone > Input volume.")


def _show_match(console: Console, m: Match | None) -> None:
    if m is not None and m.checked:
        who = f"{m.name} ({m.role})" if m.name else "unknown voice"
        console.print(f"[dim]  🔊 {who} · match {m.score:.2f}[/]")


def run_voice(cfg: Config, console: Console, voice: Voice, gate, ask: Callable[[str], str | None],
              after_request: Callable[[], None], announce: bool = True,
              cancel: Callable[[], None] = lambda: None) -> None:
    """ask(text) runs one request (its reply streams into voice.speaker) and returns an error message or None.
    gate is the PermissionGate: its role is set from voice ID before each request.
    announce=False starts silently (background mode at Windows login)."""
    title, name = cfg.user_title, cfg.assistant_name
    v = cfg.voice
    if announce:
        voice.say(f"{name} online. Say 'Hey {name}' whenever you need me, {title}.")
    if voice.vid and not voice.vid.enabled:
        console.print("[yellow]Voice ID is on, but no voice is enrolled yet, so I'll obey anyone.[/] "
                      "Enroll yours with: [bold].venv\\Scripts\\python -m jarvis --enroll YourName[/]")
    stranger_line = "I'm sorry, I don't recognise your voice, so I can't take instructions from you."

    def allowed(m: Match | None, current: Match | None) -> tuple[bool, Match | None]:
        """Decide whether to obey, and who the conversation is with now."""
        if m is None:                      # voice ID off / nobody enrolled: obey as before
            return True, None
        from jarvis import ghost
        if ghost.PROTOCOL.active and m.checked and m.role != "owner":   # lockdown: the owner's voice only
            return False, current
        if m.checked:
            if m.name:
                return True, m
            return v["strangers"] == "guest", Match("a guest", "guest", m.score)
        # Too short to check: carry on with whoever this conversation is with.
        if current is not None:
            return True, current
        return v["strangers"] == "guest", Match("a guest", "guest", 0.0)

    def emit_match(m: Match | None) -> None:
        _show_match(console, m)
        if m is not None and m.checked:
            bus.emit("voice_id", name=m.name, role=m.role, score=m.score)

    while True:
        hint = f"'Hey {name}'" + (" or a double clap" if voice.clap else "")
        console.print(f"\n[dim]Listening for {hint}… (Ctrl+C to quit)[/]")
        bus.emit("state", value="standby")
        bus.emit("sleep")
        try:
            pending = voice.wait_for_wake()  # a request said in the same breath as the name, or ''
        except KeyboardInterrupt:
            break
        follow_up = False
        keep_buffer = False   # after an interruption: keep what the user is saying instead of clearing it
        current: Match | None = None
        wake_audio = voice.wake_audio
        gate.forget_approvals()  # "edit files in X" approvals last for one conversation
        context = ""  # something JARVIS said first (an alert) that the next request may refer to

        booting = voice.dormant  # first wake after start-up or "shut down": full boot animation and line
        if voice.woke_by == "alert":
            alert = voice.alerts.get_nowait()
            bus.emit("wake", boot=booting)
            voice.dormant = False
            bus.emit("alert", title=alert["title"], text=alert["text"])
            console.print(f"\n[bold yellow]⚠ {alert['title']}:[/] {alert['text']}")
            sounds.play(sounds.WAKE)
            voice.say(alert["speak"])
            context = f'[You just alerted the user: "{alert["speak"]}" Details: {alert["text"]}] '
            follow_up = True  # they may answer ("yes, fix it") without the wake word
        else:
            # Check the voice that woke us before showing anything (clap/hotkey: checked on the request).
            m = voice.identify(wake_audio) if wake_audio is not None else None
            if m is not None and m.checked:
                emit_match(m)
                ok, current = allowed(m, None)
                if not ok:
                    console.print("[red]  ✗ Not an approved voice; ignoring.[/]")
                    voice.say(stranger_line)
                    continue
            bus.emit("wake", boot=booting)
            voice.dormant = False
            if len(pending.split()) < 2:  # just "Hey JARVIS" or a clap: greet, then listen for the request
                sounds.play(sounds.WAKE)
                bus.emit("state", value="speaking")
                if voice.acknowledge(booting) and cfg.morning_briefing:
                    pending = "[First time we've talked today] Give me a quick morning briefing."

        while True:  # one conversation: the first request, then follow-ups without the wake word
            try:
                overheard = False
                if len(pending.split()) >= 2:
                    text, audio = pending, wake_audio
                    voice.last_gap = None
                else:
                    # A follow-up heard without the wake word might be meant for someone else in the room.
                    overheard = follow_up and not keep_buffer and not context
                    console.print("[dim cyan]  ● listening…[/]")
                    bus.emit("state", value="listening")
                    text = voice.hear(v["follow_up_seconds"] if follow_up else 7, fresh=not keep_buffer)
                    keep_buffer = False
                    if voice.was_injected:   # tapped on the HUD: clearly for JARVIS
                        overheard = False
                    if text and STOP_ONLY.fullmatch(text):   # just "stop" / "okay stop": done, back to listening
                        console.print(f"\n[bold green]You ›[/] {text}")
                        continue
                    audio = voice.last_audio
                pending = ""
            except KeyboardInterrupt:
                break
            from jarvis import stark
            if not text:
                if stark.ENGINE.on:   # Stark mode: stay in the conversation, hands-free, until it's turned off
                    follow_up = True
                    continue
                console.print("[dim]  (didn't hear a request; going back to sleep)[/]")
                sounds.play(sounds.SLEEP)
                break
            console.print(f"\n[bold green]You ›[/] {text}")

            m = voice.identify(audio)
            # Right after JARVIS spoke, a weak voice match is almost always its own echo (garbled by Whisper so
            # the word check can't catch it): skip it and keep listening.
            if (m is not None and m.checked and voice.vid and m.score < voice.vid.threshold + 0.06
                    and voice.last_gap is not None
                    and voice.last_gap < 1.2):
                log.info("ignored likely echo %r (voice match %.2f, %.1fs after speaking)", text, m.score,
                         voice.last_gap)
                follow_up = True
                continue
            emit_match(m)
            ok, current = allowed(m, current)
            if not ok:
                # someone else, a video or the TV: ignore it quietly (answering it is what made JARVIS seem to
                # "talk to itself"), unless they called JARVIS by name, then say once why it won't obey
                console.print(f"[red]  ✗ Not your voice (match {m.score if m else 0:.2f}); ignoring.[/]")
                log.info("ignored a voice that isn't yours: %r (match %.2f)", text, m.score if m else 0)
                if voice.woke_by in ("wake word", "name") and not follow_up:
                    voice.say(stranger_line)
                    break
                follow_up = True
                continue
            gate.role = current.role if current else "owner"
            gate.speaker = current.name if current else ""
            bus.emit("user", text=text, who=(current.name if current and current.name else "YOU").upper())

            if wants_shutdown(text):  # "JARVIS, shut down": power down; the next wake boots up again
                if current is not None and current.role == "guest":
                    voice.say(f"Only my owner can shut me down.")
                    continue
                bus.emit("state", value="speaking")
                line = f"Powering down. Shout if you need me, {cfg.address}."
                voice.mic.paused = True
                voice.speaker.say_prepared(line, voice._clips)
                bus.emit("shutdown")
                voice.finish_speaking()
                voice.dormant = True
                sounds.play(sounds.SLEEP)
                break

            if DISMISS.match(text):  # goodbye / that's all: close the HUD and go back to the background
                bus.emit("state", value="speaking")
                n = cfg.address
                voice.say(random.choice([f"Cool, catch you later, {n}.", "Alright, I'll be right here.",
                                         f"Sounds good. Shout if you need me.", f"Later, {n}!"]))
                break

            # Tell the brain when someone other than the owner is speaking.
            if current and current.role != "owner":
                text = f"[Voice ID: this is {current.name}, a {current.role} user, not the owner.] {text}"
            text, context = context + text, ""
            if overheard and not _NAME_RE.search(text):   # saying "Jarvis" makes it clearly addressed
                text = "[Heard without the wake word] " + text
            if stark.ENGINE.on:   # tell the brain what's on screen, so "open up benzene" means the molecule viewer
                text = f"[Stark mode is on, {stark.ENGINE.mode} view; the user is hands-free in front of the camera] " + text

            sounds.play(sounds.DONE, wait=False)
            bus.emit("state", value="thinking")
            started = time.monotonic()
            barge = BargeIn(voice, cancel).start() if v.get("barge_in", True) else None
            try:
                error = ask(text)
                if error and not (barge and barge.triggered):
                    voice.speaker.say(error, wait=False)
                voice.finish_speaking(barge)
            except KeyboardInterrupt:
                voice.speaker.stop()
                if voice.quitting:
                    break
                console.print("\n[yellow]Cancelled.[/]")
            finally:
                if barge:
                    barge.stop()
            console.print()
            after_request()
            console.print(f"[dim]  ⏱ {time.monotonic() - started:.1f}s[/]")
            from jarvis.brain.agent import IGNORED
            if IGNORED.is_set() and stark.ENGINE.on:   # not for JARVIS, but stay hands-free in Stark mode
                log.info("ignored overheard speech (Stark mode): %r", text)
                continue
            if IGNORED.is_set():   # that wasn't for JARVIS: say nothing, go back to waiting for "Hey Jarvis"
                log.info("ignored overheard speech: %r", text)
                console.print("[dim]  (that wasn't for me; going back to sleep)[/]")
                break
            follow_up = True
            if barge and barge.triggered:  # the user cut in: stop talking and listen to them
                console.print(f"[dim cyan]  (interrupted{': ' + barge.heard if barge.heard else ''}, listening)[/]")
                bus.emit("state", value="listening")
                rest = re.sub(r"\b(hey|ok(ay)?|stop|wait|hold on|enough|shut up|be quiet|quiet|pause|cancel|never ?mind|"
                              r"jarvis|please|no)\b", " ", barge.heard, flags=re.I)
                rest = re.sub(r"^[\W_]+|[\W_]+$", "", re.sub(r"\s+", " ", rest))
                if len(rest.split()) >= 2:   # "stop, open Chrome instead" -> do that next
                    pending, wake_audio = rest, None
                else:   # just "stop": let JARVIS's cut-off voice die away first, then listen fresh
                    keep_buffer = False
        if voice.quitting:
            break

    bus.emit("state", value="standby")
    gate.role, gate.speaker = "owner", ""
    voice.speaker.stop()
    voice.say(f"Goodbye, {title}.")
    voice.mic.close()
