"""The voice loop: wait for "Hey JARVIS", listen, think, speak, then listen for a follow-up.

After a reply, JARVIS keeps listening for a few seconds, so you can carry on talking without
saying "Hey JARVIS" again. Silence (or "that's all") sends it back to waiting for the wake word.
"""

from __future__ import annotations

import collections
import logging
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


def wake_remainder(text: str) -> str | None:
    """If the text calls JARVIS, return what was said after the name ('' for just the name), else None."""
    m = WAKE_NAME.search(text)
    if not m:
        return None
    return text[m.end():].strip(" ,.!?-").strip()


def is_yes(text: str) -> bool:
    return bool(YES.search(text)) and not NO.search(text)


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
        self.wake = WakeWord(v["wake_threshold"])
        self.recorder = Recorder(end_silence=v["end_silence"], max_seconds=v["max_request_seconds"])
        self.speaker = Speaker(v["tts_voice"], v["tts_rate"])
        self.mic = Microphone(gain=float(v["mic_gain"]), device=v["mic_device"])
        self.clap = ClapDetector(float(v["clap_sensitivity"])) if v["clap_wake"] else None
        self.vid = VoiceID(float(v["voice_id_threshold"])) if v["voice_id"] else None
        self._manual = threading.Event()            # set by the hotkey or a click on the HUD
        self.alerts: queue.Queue[dict] = queue.Queue()  # proactive alerts (error watcher, sentinel)
        self._manual_source = ""
        self.woke_by = ""                           # "wake word" | "name" | "clap" | "hotkey" | "hud"
        self.wake_audio: np.ndarray | None = None   # the speech that woke JARVIS (for voice ID)
        self.last_audio: np.ndarray | None = None   # the last thing hear() recorded
        self.muted = False                          # tray "pause listening": ignore the mic entirely
        self.quitting = False                       # set by the tray's Quit, so Ctrl+C-style interrupts exit
        # Short lines are made in the background at start-up, so they play instantly when needed.
        self._clips: dict[str, np.ndarray] = {}
        self._greeted_on = ""                       # date of the last full greeting
        self._last_progress = 0.0
        threading.Thread(target=self.speaker.prepare, args=(self._greeting_texts() + list(self._progress_lines().values()),
                                                            self._clips), daemon=True, name="prepare-clips").start()

    def trigger(self, source: str) -> None:
        """Wake JARVIS without speaking (hotkey, HUD click, tray)."""
        self._manual_source = source
        self._manual.set()

    # ------------------------------------------------------------ what JARVIS says on its own

    def _greeting_texts(self) -> list[str]:
        t = self.cfg.user_title
        return [f"Good {p}, {t}. How can I help?" for p in ("morning", "afternoon", "evening")] + \
               [f"Yes, {t}?", f"Welcome back, {t}.", f"At your service, {t}.", f"I'm listening, {t}.", f"Go ahead, {t}."]

    def _progress_lines(self) -> dict[str, str]:
        t = self.cfg.user_title
        return {
            "plan": f"On it, {t}. Planning that out now.",
            "code": f"Give me a moment, {t}. I'm looking into the code.",
            "write": f"Drafting that for you now, {t}.",
            "think": f"One moment, {t}. Thinking it through.",
            "start_project": "Setting up the project.",
            "check_project": "Running the checks.",
            "run_command": "Running that now.",
            "watch_project": "Starting the watcher.",
            "still": f"Still working on it, {t}.",
        }

    def acknowledge(self) -> None:
        """Answer the wake word out loud: a full greeting on the first wake of the day, then short ones."""
        texts = self._greeting_texts()
        today = datetime.now().strftime("%Y-%m-%d")
        if self._greeted_on != today:
            hour = datetime.now().hour
            text = texts[0 if hour < 12 else 1 if hour < 17 else 2]
            self._greeted_on = today
        else:
            text = random.choice(texts[3:])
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
            text = self.stt.transcribe(audio)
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

    def hear(self, start_timeout: float, fresh: bool = True) -> str:
        """Listen for one utterance and return its text ('' if nothing was said).
        fresh=False keeps audio already buffered (speech that started right after the wake word)."""
        if fresh:
            self.mic.drain()
        self.last_audio = None
        for _ in range(2):  # a second try if all we caught was the tail of "Hey Jarvis"
            audio = self.recorder.record(self.mic, start_timeout)
            if audio is None:
                log.info("hear: no speech within %.0fs", start_timeout)
                return ""
            self.last_audio = audio
            raw = self.stt.transcribe(audio)
            text = WAKE_ECHO.sub("", raw).strip(" ,.!?-")
            log.info("hear: %r (%.1fs of audio)", raw, len(audio) / 16000)
            if text or not raw:
                return text
        return ""

    def say(self, text: str) -> None:
        self.mic.paused = True  # don't hear ourselves
        try:
            self.speaker.say(text)
        finally:
            self.mic.paused = False

    def finish_speaking(self) -> None:
        self.mic.paused = True
        try:
            self.speaker.flush()
            self.speaker.wait()
        finally:
            self.mic.paused = False

    def confirm(self, action: str) -> bool:
        """Spoken yes/no for actions that need permission."""
        self.finish_speaking()
        self.console.print(f"\n[bold yellow]  ⚠  Permission needed:[/] {action}. [dim](say yes or no)[/]")
        self.say(f"{action}. Shall I go ahead, {self.cfg.user_title}?")
        answer = self.hear(start_timeout=7)
        self.console.print(f"[bold green]  You ›[/] {answer or '(no answer)'}")
        if self.vid and self.vid.enabled and self.last_audio is not None:
            m = self.vid.identify(self.last_audio)
            if m.checked and (m.name is None or m.role == "guest"):  # a short "yes" can't be checked
                self.console.print(f"[red]  ✗ That answer wasn't from an approved voice "
                                   f"(match {m.score:.2f}). Not proceeding.[/]")
                return False
        return is_yes(answer)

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
                console.print(f"  voice: {m.name or 'unknown'}" + (f" ({m.role})" if m.role else "")
                              + f", match {m.score:.2f} (needs {voice.vid.threshold:.2f})")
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
              after_request: Callable[[], None], announce: bool = True) -> None:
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
        current: Match | None = None
        wake_audio = voice.wake_audio
        gate.forget_approvals()  # "edit files in X" approvals last for one conversation
        context = ""  # something JARVIS said first (an alert) that the next request may refer to

        if voice.woke_by == "alert":
            alert = voice.alerts.get_nowait()
            bus.emit("wake", boot=False)
            bus.emit("alert", title=alert["title"], text=alert["text"])
            console.print(f"\n[bold yellow]⚠ {alert['title']}:[/] {alert['text']}")
            sounds.play(sounds.WAKE)
            voice.say(alert["speak"])
            context = f'[You just alerted the user: "{alert["speak"]}" Details: {alert["text"]}] '
            follow_up = True  # they may answer ("yes, fix it") without the wake word
        else:
            bus.emit("wake", boot=True)
            # Check the voice that woke us before greeting it (clap/hotkey: checked on the request).
            m = voice.identify(wake_audio) if wake_audio is not None and len(pending.split()) < 2 else None
            if m is not None and m.checked:
                emit_match(m)
                ok, current = allowed(m, None)
                if not ok:
                    console.print("[red]  ✗ Not an approved voice; ignoring.[/]")
                    voice.say(stranger_line)
                    continue
            if len(pending.split()) < 2:  # just "Hey JARVIS" or a clap: greet, then listen for the request
                sounds.play(sounds.WAKE)
                bus.emit("state", value="speaking")
                voice.acknowledge()

        while True:  # one conversation: the first request, then follow-ups without the wake word
            try:
                if len(pending.split()) >= 2:
                    text, audio = pending, wake_audio
                else:
                    console.print("[dim cyan]  ● listening…[/]")
                    bus.emit("state", value="listening")
                    text = voice.hear(v["follow_up_seconds"] if follow_up else 7)
                    audio = voice.last_audio
                pending = ""
            except KeyboardInterrupt:
                break
            if not text:
                console.print("[dim]  (didn't hear a request; going back to sleep)[/]")
                sounds.play(sounds.SLEEP)
                break
            console.print(f"\n[bold green]You ›[/] {text}")

            m = voice.identify(audio)
            emit_match(m)
            ok, current = allowed(m, current)
            if not ok:
                console.print("[red]  ✗ Not an approved voice; ignoring.[/]")
                voice.say(stranger_line)
                break
            gate.role = current.role if current else "owner"
            gate.speaker = current.name if current else ""
            bus.emit("user", text=text, who=(current.name if current and current.name else "YOU").upper())

            if DISMISS.match(text):  # goodbye / that's all: close the HUD and go back to the background
                bus.emit("state", value="speaking")
                voice.say(random.choice([f"Very good, {title}. I'll be here.", f"Of course, {title}. Call if you need me.",
                                         f"Standing by, {title}."]))
                break

            # Tell the brain when someone other than the owner is speaking.
            if current and current.role != "owner":
                text = f"[Voice ID: this is {current.name}, a {current.role} user, not the owner.] {text}"
            text, context = context + text, ""

            sounds.play(sounds.DONE, wait=False)
            bus.emit("state", value="thinking")
            started = time.monotonic()
            try:
                error = ask(text)
                if error:
                    voice.speaker.say(error, wait=False)
                voice.finish_speaking()
            except KeyboardInterrupt:
                voice.speaker.stop()
                if voice.quitting:
                    break
                console.print("\n[yellow]Cancelled.[/]")
            console.print()
            after_request()
            console.print(f"[dim]  ⏱ {time.monotonic() - started:.1f}s[/]")
            follow_up = True
        if voice.quitting:
            break

    bus.emit("state", value="standby")
    gate.role, gate.speaker = "owner", ""
    voice.speaker.stop()
    voice.say(f"Goodbye, {title}.")
    voice.mic.close()
