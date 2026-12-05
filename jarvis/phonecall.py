"""AI phone calls over WhatsApp: JARVIS calls someone from the user's WhatsApp, introduces itself as the user's AI
assistant, has a short conversation to get what the user asked for, hangs up, and reports back.

Audio path (needs the free VB-CABLE driver, https://vb-audio.com/Cable/):
  JARVIS's voice  -> "CABLE Input" playback device -> "CABLE Output" mic, which WhatsApp uses during the call
  their voice     -> WhatsApp plays it on the laptop speakers -> JARVIS records that (WASAPI loopback)
For the call, Windows' default microphone is switched to CABLE Output (so WhatsApp picks it up) and switched back
afterwards. JARVIS's own mic stream stays on the real microphone the whole time."""

from __future__ import annotations

import ctypes
import json
import logging
import queue
import re
import threading
import time
import warnings
from datetime import datetime
from typing import Any

import numpy as np

from jarvis.config import DATA_DIR
from jarvis.events import bus

log = logging.getLogger(__name__)
CALLS_DIR = DATA_DIR / "calls"
ACTIVE = threading.Event()     # set during a call: JARVIS's own listener only listens for "cut the call"
ABORT = threading.Event()      # "cut the call" / the HUD's hang-up button
STT_LOCK = threading.Lock()    # the call and the "cut the call" listener share one Whisper: one at a time
SPEAKER = None                 # JARVIS's normal voice (set by main): never mistaken for the other person
CALL_STOP = re.compile(r"\b(cut|end|stop|drop|cancel|disconnect|kill)\b\W*(\w+\W+){0,2}call\b|\bhang\s*up\b|"
                       r"\bcut it\b|\bend it\b", re.I)


class _AnyOf:
    """is_set() if any of several events is set."""

    def __init__(self, *events: threading.Event) -> None:
        self.events = events

    def is_set(self) -> bool:
        return any(e.is_set() for e in self.events)
STT = None                     # the voice session's Whisper (set by main); loaded on demand otherwise
CFG = None
CABLE_URL = "https://vb-audio.com/Cable/"
HALLUCINATIONS = {"", "you", "thank you", "thanks for watching", "bye", "uh", "um", "hmm"}


# ---------------------------------------------------------------------------------------------- Windows audio

def _policy_config():
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IPolicyConfig(IUnknown):   # undocumented but stable since Windows 7: sets the default audio device
        _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
        _methods_ = [COMMETHOD([], HRESULT, n) for n in (
            "GetMixFormat", "GetDeviceFormat", "ResetDeviceFormat", "SetDeviceFormat", "GetProcessingPeriod",
            "SetProcessingPeriod", "GetShareMode", "SetShareMode", "GetPropertyValue", "SetPropertyValue")] + [
            COMMETHOD([], HRESULT, "SetDefaultEndpoint", (["in"], ctypes.c_wchar_p, "deviceId"),
                      (["in"], ctypes.c_uint, "role")),
            COMMETHOD([], HRESULT, "SetEndpointVisibility", (["in"], ctypes.c_wchar_p, "deviceId"),
                      (["in"], ctypes.c_int, "visible"))]
    return comtypes.CoCreateInstance(GUID("{870af99c-171d-4f9e-af0d-e63df40c2bc9}"), IPolicyConfig,
                                     comtypes.CLSCTX_ALL)


def capture_defaults() -> dict[int, str]:
    """Current default recording device for each role (0 console, 1 multimedia, 2 communications)."""
    import comtypes
    from pycaw.constants import CLSID_MMDeviceEnumerator
    from pycaw.pycaw import IMMDeviceEnumerator
    e = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    return {role: e.GetDefaultAudioEndpoint(1, role).GetId() for role in (0, 1, 2)}


def set_capture_default(ids: dict[int, str] | str) -> None:
    pc = _policy_config()
    for role in (0, 1, 2):
        dev = ids if isinstance(ids, str) else ids.get(role)
        if dev:
            pc.SetDefaultEndpoint(dev, role)


def find_cable() -> tuple[int | None, str | None]:
    """(sounddevice index of the 'CABLE Input' speaker, Windows id of the 'CABLE Output' microphone)."""
    import sounddevice as sd
    from pycaw.pycaw import AudioUtilities
    play = None
    apis = {i: a["name"] for i, a in enumerate(sd.query_hostapis())}
    for i, d in enumerate(sd.query_devices()):
        if "cable input" in d["name"].lower() and d["max_output_channels"] > 0:
            if play is None or "MME" in apis.get(d["hostapi"], ""):   # MME resamples for us
                play = i
    mic = None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for dev in AudioUtilities.GetAllDevices():
            name = (getattr(dev, "FriendlyName", "") or "").lower()
            if "cable output" in name and str(dev.id).startswith("{0.0.1."):   # a capture endpoint
                mic = dev.id
    return play, mic


# ---------------------------------------------------------------------------------------------- WhatsApp call window

def call_state() -> str:
    """'active' while WhatsApp Desktop shows a call (its end-call button), else 'none'. Takes ~0.1-0.5 s."""
    from jarvis.comms import uia
    try:
        return "active" if uia.call_active() else "none"
    except Exception:
        return "unknown"


def hang_up() -> bool:
    from jarvis.comms import uia
    try:
        btn = uia.find_button(uia.END_NAMES)
        return bool(btn is not None and uia.press(btn))
    except Exception as e:
        log.warning("hang up: %s", e)
        return False


MUTED_FILE = CALLS_DIR / "muted_apps.json"


class OtherAppsMuted:
    """During an AI call, silence every app except WhatsApp (videos, music, Discord, system sounds), so the only
    thing JARVIS hears on the speakers is the person it called. Everything is unmuted afterwards."""

    KEEP_PIDS: set[int] = set()   # extra apps to leave audible (tests use this for a fake caller)

    def __init__(self) -> None:
        self.muted: set[int] = set()
        self.names: set[str] = set()
        self.refresh()

    @staticmethod
    def _sessions():
        from pycaw.pycaw import AudioUtilities
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return AudioUtilities.GetAllSessions()

    def refresh(self) -> None:
        """Mute any non-WhatsApp app that's (still or newly) audible."""
        try:
            for s in self._sessions():
                p = s.Process
                name = (p.name() if p else "").lower()
                pid = p.pid if p else 0
                if "whatsapp" in name or pid in self.KEEP_PIDS or name in ("python.exe", "pythonw.exe"):
                    continue   # WhatsApp is the call; python is JARVIS itself
                vol = s.SimpleAudioVolume
                if not vol.GetMute():
                    vol.SetMute(1, None)
                    self.muted.add(pid)
                    self.names.add(name or "(system)")
            CALLS_DIR.mkdir(parents=True, exist_ok=True)
            MUTED_FILE.write_text(json.dumps({"pids": sorted(self.muted), "names": sorted(self.names)}), encoding="utf-8")
        except Exception as e:
            log.debug("muting other apps: %s", e)

    def restore(self) -> None:
        unmute(self.muted, self.names)
        self.muted.clear()
        self.names.clear()


def unmute(pids, names=()) -> None:
    pids, names = set(pids), set(names) | {"python.exe", "pythonw.exe"}   # JARVIS is never left muted
    try:
        for s in OtherAppsMuted._sessions():
            p = s.Process
            pid, name = (p.pid if p else 0), ((p.name() if p else "(system)").lower())
            if (pid in pids or name in names) and s.SimpleAudioVolume.GetMute():
                s.SimpleAudioVolume.SetMute(0, None)
    except Exception as e:
        log.warning("unmuting apps: %s", e)
    MUTED_FILE.unlink(missing_ok=True)


MIC_FILE = CALLS_DIR / "previous_mic.json"


def restore_leftovers() -> None:
    """If JARVIS stopped in the middle of a call: unmute the apps it had muted and give back the real microphone."""
    try:
        if MUTED_FILE.exists():
            saved = json.loads(MUTED_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, list):
                saved = {"pids": saved, "names": []}
            unmute(saved.get("pids", []), saved.get("names", []))
        else:
            unmute([], [])   # at least make sure JARVIS itself isn't muted
    except Exception:
        pass
    try:
        if MIC_FILE.exists():
            set_capture_default({int(k): v for k, v in json.loads(MIC_FILE.read_text(encoding="utf-8")).items()})
            MIC_FILE.unlink(missing_ok=True)
    except Exception:
        log.exception("restoring the microphone after an interrupted call")


def log_whatsapp_devices() -> None:
    """Which speaker / microphone WhatsApp is actually using (for diagnosing calls)."""
    try:
        import comtypes
        import psutil
        from pycaw.pycaw import AudioUtilities, IAudioSessionControl2, IAudioSessionManager2
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            found = []
            for dev in AudioUtilities.GetAllDevices():
                if "Active" not in str(dev.state):
                    continue
                # QueryInterface (not a cast): a cast shares the COM pointer without a reference of its own,
                # and the double release when both wrappers are freed crashes the whole process
                mgr = dev._dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None) \
                    .QueryInterface(IAudioSessionManager2)
                en = mgr.GetSessionEnumerator()
                for i in range(en.GetCount()):
                    ctl = en.GetSession(i).QueryInterface(IAudioSessionControl2)
                    try:
                        if "whatsapp" in psutil.Process(ctl.GetProcessId()).name().lower():
                            kind = "mic" if str(dev.id).startswith("{0.0.1.") else "speaker"
                            found.append(f"{kind}={dev.FriendlyName}[{'active' if ctl.GetState() == 1 else 'idle'}]")
                    except Exception:
                        pass
        log.info("call: WhatsApp audio devices: %s", ", ".join(found) or "none found")
    except Exception as e:
        log.info("call: couldn't read WhatsApp's audio devices: %s", e)


class CallMonitor:
    """Watches the WhatsApp call in the background (never blocks the conversation): notices when the call
    window appears and when it goes away (they hung up / declined)."""

    def __init__(self, quiet: "OtherAppsMuted | None" = None) -> None:
        self.seen = threading.Event()
        self.ended = threading.Event()
        self._stop = threading.Event()
        self.quiet = quiet
        threading.Thread(target=self._run, daemon=True, name="call-monitor").start()

    def _run(self) -> None:
        import comtypes
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        gone = 0
        while not self._stop.wait(1.0):
            if self.quiet is not None:
                self.quiet.refresh()   # an app that starts playing mid-call gets muted too
            st = call_state()
            if st == "active":
                self.seen.set()
                gone = 0
            elif st == "none" and self.seen.is_set():
                gone += 1
                if gone >= 2:
                    self.ended.set()
                    return

    def stop(self) -> None:
        self._stop.set()


# ---------------------------------------------------------------------------------------------- the call

class Line:
    """Listens to the other person (loopback of the speakers) and speaks into the call (CABLE Input)."""

    def __init__(self, play_device: int) -> None:
        self.play_device = play_device
        self.said: list[str] = []
        self.error = ""
        self.heard_any = False     # any sound at all from the speakers during the call
        self.ref = 0.02            # recent loudness of the line, for automatic gain
        self._stream = None         # one continuous output stream into the call (no gaps between sentences)
        self._sr = 0
        self._play_lock = threading.Lock()
        self.turn_end_t = 0.0       # when they stopped talking (for the timing log)
        self.stt_s = 0.0
        self.q: queue.Queue[np.ndarray] = queue.Queue()
        self._stop = threading.Event()
        threading.Thread(target=self._rec, daemon=True, name="call-listen").start()

    def _rec(self) -> None:
        import pythoncom
        import contextlib
        import soundcard as sc
        from jarvis.voice.audiodev import VIRTUAL
        pythoncom.CoInitialize()
        try:
            with warnings.catch_warnings(), contextlib.ExitStack() as stack:
                warnings.simplefilter("ignore")
                # Listen on every real speaker device: WhatsApp may play the call on any of them.
                names = [spk.name for spk in sc.all_speakers() if not VIRTUAL.search(spk.name)]
                recs = []
                for n in names:
                    try:
                        mic = sc.get_microphone(id=n, include_loopback=True)
                        recs.append((n, stack.enter_context(mic.recorder(samplerate=16000, channels=1, blocksize=1280))))
                    except Exception as e:
                        log.warning("call: can't listen on %s: %s", n, e)
                if not recs:
                    raise RuntimeError("no speaker device could be recorded")
                log.info("call: listening on %s", ", ".join(n for n, _ in recs))
                peaks: dict[str, float] = {n: 0.0 for n, _ in recs}
                last_log = time.monotonic()
                while not self._stop.is_set():
                    got = [(n, r.record(numframes=1280)[:, 0].astype(np.float32)) for n, r in recs]
                    for n, c in got:
                        peaks[n] = max(peaks[n], float(np.abs(c).max()) if len(c) else 0.0)
                    if time.monotonic() - last_log > 4:
                        log.info("call audio levels: %s", ", ".join(f"{n[:22]} {v:.3f}" for n, v in peaks.items()))
                        self.heard_any = self.heard_any or max(peaks.values()) > 0.01
                        peaks = {n: 0.0 for n in peaks}
                        last_log = time.monotonic()
                    if SPEAKER is not None and getattr(SPEAKER, "speaking", False):
                        continue   # that's JARVIS talking in the room ("On it, boss"), not the other person
                    self.q.put(max((c for _, c in got), key=lambda c: float(np.sqrt(np.mean(c * c))) if len(c) else 0))
        except Exception as e:
            log.exception("call listener failed")
            self.error = str(e)

    def close(self) -> None:
        self._stop.set()
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass

    @staticmethod
    def synth(text: str) -> tuple[np.ndarray, int]:
        from jarvis.voice.tts import kokoro
        v = (CFG.voice if CFG else {}) or {}
        audio, sr = kokoro().create(text, voice=v.get("kokoro_voice", "bm_george"),
                                    speed=float(v.get("kokoro_speed", 1.0)), lang="en-gb")
        return np.asarray(audio, np.float32), sr

    def _out(self, sr: int):
        import sounddevice as sd
        if self._stream is None or self._sr != sr:
            if self._stream is not None:
                self._stream.close()
            self._stream = sd.OutputStream(samplerate=sr, channels=1, dtype="float32", device=self.play_device,
                                           latency="low")
            self._stream.start()
            self._sr = sr
        return self._stream

    def _requeue(self, chunks) -> None:
        rest = []
        while True:
            try:
                rest.append(self.q.get_nowait())
            except queue.Empty:
                break
        for c in list(chunks) + rest:
            self.q.put(c)

    def _play(self, audio: np.ndarray, sr: int, stop=None, barge: bool = True) -> bool:
        """Play into the call. Returns True if the other person started talking over us: then we stop at once
        and keep what they said for listen()."""
        from openwakeword.vad import VAD
        with self._play_lock:
            out = self._out(sr)
            vad = VAD() if barge else None
            held: list[np.ndarray] = []
            run, block = 0, sr // 10
            for i in range(0, len(audio), block):
                if stop is not None and stop.is_set():
                    return False
                out.write((audio[i:i + block] * 0.9).reshape(-1, 1))
                while True:
                    try:
                        c = self.q.get_nowait()
                    except queue.Empty:
                        break
                    held.append(c)
                    if vad is not None:
                        g = np.clip(c * min(25.0, 0.12 / self.ref), -1, 1)
                        run = run + 1 if vad.predict((g * 32767).astype(np.int16), frame_size=640) >= 0.5 else 0
                if barge and run >= 5:            # ~0.4 s of them talking over us: stop and listen
                    self._requeue(held[-15:])
                    log.info("call: they talked over JARVIS; stopping to listen")
                    return True
            self._requeue(held[-4:])              # their reply may start just as we finish: keep that bit
            return False

    def say(self, text: str, prepared: tuple[np.ndarray, int] | None = None, stop=None) -> bool:
        """Speak one line into the call (True if they interrupted)."""
        audio, sr = prepared or self.synth(text)
        if text:
            self.said.append(text)
        return self._play(audio, sr, stop)

    def play_async(self, prepared: tuple[np.ndarray, int]) -> threading.Thread:
        """A quick acknowledgement ("Mm-hmm") right away, while the real answer is still being worked out."""
        t = threading.Thread(target=self._play, args=(prepared[0], prepared[1], None, False), daemon=True)
        t.start()
        return t

    def speak_stream(self, deltas, stop=None, after: threading.Thread | None = None, first_fix=None):
        """Speak a reply while it's still being written: each sentence is turned into speech as soon as it's
        complete, and plays while the next is being generated. Returns (spoken text, interrupted, ended)."""
        sent_q: queue.Queue = queue.Queue()
        audio_q: queue.Queue = queue.Queue()
        flags = {"end": False, "first": True}

        def produce() -> None:
            buf = ""
            try:
                for d in deltas:
                    buf += d
                    while True:
                        m = re.search(r"(?<=[.!?])\s+", buf)
                        if not m:
                            break
                        sent_q.put(buf[:m.start()])
                        buf = buf[m.end():]
                if buf.strip():
                    sent_q.put(buf)
            except Exception:
                log.exception("call: reply stream failed")
            finally:
                sent_q.put(None)

        def synthesize() -> None:
            while True:
                text = sent_q.get()
                if text is None:
                    audio_q.put(None)
                    return
                if "[END]" in text:
                    flags["end"] = True
                    text = text.replace("[END]", "")
                text = text.strip()
                if flags["first"] and first_fix and text:
                    text = first_fix(text)
                flags["first"] = False
                if text:
                    audio_q.put((text, self.synth(text)))
        threading.Thread(target=produce, daemon=True).start()
        threading.Thread(target=synthesize, daemon=True).start()
        if after is not None:
            after.join(timeout=4)          # let the "mm-hmm" finish first
        spoken, interrupted = [], False
        while True:
            try:
                item = audio_q.get(timeout=25)
            except queue.Empty:
                break
            if item is None or (stop is not None and stop.is_set()):
                break
            text, (audio, sr) = item
            if not spoken and self.turn_end_t:
                log.info("call timing: first words %.2fs after they stopped talking (speech-to-text %.2fs)",
                         time.monotonic() - self.turn_end_t, self.stt_s)
            spoken.append(text)
            self.said.append(text)
            if self._play(audio, sr, stop):
                interrupted = True
                break
        return " ".join(spoken), interrupted, flags["end"]

    def listen(self, start_timeout: float, end_silence: float = 0.55, max_seconds: float = 25, abort=None) -> str:
        """Their next utterance as text ('' if they said nothing in time, or abort was set: the call ended)."""
        from openwakeword.vad import VAD
        global STT
        if STT is None:
            from jarvis.voice.stt import Transcriber
            STT = Transcriber()
        vad, buf, silence, started = VAD(), [], 0.0, False
        deadline = time.monotonic() + start_timeout
        while True:
            if abort is not None and abort.is_set() and not started:
                return ""
            try:
                chunk = self.q.get(timeout=0.5)
            except queue.Empty:
                if not started and time.monotonic() > deadline:
                    return ""
                continue
            rms = float(np.sqrt(np.mean(chunk * chunk))) if len(chunk) else 0.0
            self.ref = max(rms, self.ref * 0.995, 0.004)            # follows the loudest recent level
            boosted = np.clip(chunk * min(25.0, 0.12 / self.ref), -1, 1)   # quiet calls still look like speech
            speech = vad.predict((boosted * 32767).astype(np.int16), frame_size=640) >= 0.5
            if speech:
                started, silence = True, 0.0
                buf.append(chunk)
            elif started:
                buf.append(chunk)
                silence += 0.08
                if silence >= end_silence:
                    break
            elif time.monotonic() > deadline:
                return ""
            if started and len(buf) * 0.08 > max_seconds:
                break
        self.turn_end_t = time.monotonic()
        audio = np.concatenate(buf)
        peak = float(np.abs(audio).max()) or 1.0
        with STT_LOCK:
            text = STT.transcribe((audio / peak * 0.6).astype(np.float32)).strip()
        self.stt_s = time.monotonic() - self.turn_end_t
        log.info("call: heard %.1fs of speech -> %r", len(audio) / 16000, text)
        if text.lower().strip(" .!?,") in HALLUCINATIONS:
            return self.listen(max(0.5, deadline - time.monotonic()), end_silence, max_seconds, abort)
        # Anything that's just JARVIS's own words coming back is not the other person.
        from jarvis.voice.session import strip_echo
        mine = list(getattr(SPEAKER, "recent", []) or []) + self.said[-3:]
        kept = strip_echo(text, mine) if mine else text
        if not kept:
            log.info("call: ignored our own voice %r", text)
            return self.listen(max(0.5, deadline - time.monotonic()), end_silence, max_seconds, abort)
        return kept


def _brain(system: str, history: list[dict]) -> str:
    import anthropic
    model = CFG.fast_model if CFG else "claude-haiku-5-5"
    r = anthropic.Anthropic().messages.create(model=model, max_tokens=300, system=system, messages=history)
    return "".join(b.text for b in r.content if b.type == "text").strip()


def _brain_stream(system: str, history: list[dict]):
    """The reply as it's written (text pieces), so speaking can start before it's finished."""
    import anthropic
    model = CFG.fast_model if CFG else "claude-haiku-5-5"
    with anthropic.Anthropic().messages.stream(model=model, max_tokens=180, system=system, messages=history) as st:
        yield from st.text_stream


ACKS = {"neutral": ["Okay.", "Mm-hmm.", "Got it.", "Right."], "question": ["Hmm,"], "negative": ["Ah, okay."]}


def ack_kind(text: str) -> str:
    t = text.strip().lower()
    if t.endswith("?") or re.match(r"^(who|what|why|when|where|which|how|is|are|can|could|do|does|did|will|would)\b", t):
        return "question"
    if re.search(r"\b(no|not|can't|cannot|don't|won't|busy|later)\b", t):
        return "negative"
    return "neutral"


def run_call(name: str, number: str, goal: str, context: str = "", owner: str = "Vishnu",
             max_minutes: float = 6) -> dict[str, Any]:
    """Place the WhatsApp call, hold the conversation, hang up. Returns {'outcome', 'summary', 'transcript', 'file'}."""
    from jarvis.comms import whatsapp as WA
    from jarvis.voice import audiodev
    play, cable_mic = find_cable()
    if play is None or cable_mic is None:
        return {"outcome": "setup", "summary": f"The VB-CABLE audio driver isn't installed. Install it from "
                f"{CABLE_URL} (free), restart the laptop, and ask me again.", "transcript": []}
    system = (f"You are JARVIS, {owner}'s AI assistant, on a WhatsApp voice call with {name}, calling on "
              f"{owner}'s behalf. Your task: {goal}." + (f" Background from {owner}: {context}." if context else "") +
              f"\nRules: In your first line, say you're JARVIS, {owner}'s AI assistant, calling for him, then ask. "
              f"Speak naturally and warmly, 1-2 short sentences per turn, like a polite friend; it's a phone call, so "
              f"no lists or emojis. Only say what you know from the task; if asked something you don't know, say "
              f"you'll pass it on to {owner}. Never agree to payments, commitments or sharing private information; "
              f"just take a message. If they want to talk to {owner}, say he'll call back. If they're busy, ask "
              f"when's good and wrap up. When the task is done, or clearly won't happen, thank them, say goodbye "
              f"and put [END] at the very end. Output only the words to say. Each reply is spoken right after an "
              f"automatic short acknowledgement ('Okay', 'Mm-hmm', 'Hmm'), so never start with one of those: go "
              f"straight to the point, and put the most important part first.")
    transcript: list[tuple[str, str]] = []
    history: list[dict] = []
    prev_mic = capture_defaults()
    audiodev.PAUSED.set()            # JARVIS's own mic must not follow the switch
    ACTIVE.set()
    line = None
    monitor = None
    outcome = "done"
    ABORT.clear()
    stop = None
    muter = None
    try:
        t_wait = time.monotonic() + 10   # finish "On it, boss" before dialling, so it can't be mistaken for them
        while SPEAKER is not None and getattr(SPEAKER, "speaking", False) and time.monotonic() < t_wait:
            time.sleep(0.1)
        time.sleep(0.4)
        CALLS_DIR.mkdir(parents=True, exist_ok=True)
        MIC_FILE.write_text(json.dumps(prev_mic), encoding="utf-8")   # so a restart can always give it back
        set_capture_default(cable_mic)
        muter = OtherAppsMuted()   # only WhatsApp stays audible: videos/music would sound like the other person
        time.sleep(0.6)
        bus.emit("progress", text=f"Calling {name} on WhatsApp")
        bus.emit("call_status", active=True, name=name, state="ringing")
        started = WA.call(number)
        if started != "calling":
            outcome = "failed"
            return {"outcome": "failed", "summary": f"The call didn't go through: {started}", "transcript": []}
        line = Line(play)
        monitor = CallMonitor(muter)
        stop = _AnyOf(monitor.ended, ABORT)
        bye_audio = Line.synth("Sorry, I have to go now. Bye!")
        first_name = name.split()[0]
        intro = f"Hi {first_name}! This is JARVIS, {owner}'s AI assistant, calling on his behalf."
        intro_audio = Line.synth(intro)   # ready before they pick up: no awkward silence after "hello?"
        acks = {k: [Line.synth(a) for a in v] for k, v in ACKS.items()}   # instant "mm-hmm"s, also ready in advance
        # They've picked up when we hear them ("Hello?"). Answer straight away, never after a slow check.
        first = line.listen(start_timeout=50, abort=stop)
        log_whatsapp_devices()
        if not first and not ABORT.is_set() and not monitor.ended.is_set() and (line.error or not line.heard_any):
            outcome = "no audio"
            return {"outcome": outcome, "summary": (
                f"The call went through, but I couldn't hear any sound from it ({line.error or 'silence on every speaker'}), "
                f"so I couldn't talk to {name}. Check that WhatsApp's speaker is set to your laptop speakers."),
                "transcript": []}
        if not first:
            outcome = ("cancelled by you" if ABORT.is_set() else "declined" if monitor.ended.is_set()
                       else "no answer")
            return {"outcome": outcome, "summary": {"no answer": f"{name} didn't pick up.",
                                                    "declined": f"{name} declined, or the call dropped.",
                                                    "cancelled by you": "You cut the call before they answered."}[outcome],
                    "transcript": []}
        log.info("call: %s picked up (%r)", name, first)
        bus.emit("call_status", active=True, name=name, state="connected")
        transcript.append((name, first))
        system += (f'\nYou have ALREADY said your opening line: "{intro}". Don\'t greet them or introduce yourself again (no "hi again"); carry on '
                   f"straight into the request.")
        history.append({"role": "user", "content": f"[The call just connected.] {name}: {first}"})
        # Think about the next line while the greeting plays.
        pending: dict = {}
        think = threading.Thread(target=lambda: pending.update(reply=_brain(system, history)), daemon=True)
        think.start()
        transcript.append(("JARVIS", intro))
        bus.emit("notice", text=f"📞 JARVIS → {name}: {intro}")
        line.say(intro, intro_audio, stop=stop)
        think.join(timeout=20)
        quiet, t_end = 0, time.monotonic() + max_minutes * 60
        ack_thread = None

        def no_second_greeting(text: str) -> str:
            text = re.sub(rf"^\W*(hi|hello|hey|okay|ok|mm-hmm|got it|right|hmm)( again)?(,?\s*{re.escape(first_name)})?\W+",
                          "", text, flags=re.I).lstrip()
            return text[:1].upper() + text[1:]
        while time.monotonic() < t_end:
            if ABORT.is_set():   # "cut the call"
                line.say("", bye_audio)
                outcome = "cancelled by you"
                break
            if "reply" in pending:
                deltas = iter([pending.pop("reply")])
            else:
                deltas = _brain_stream(system, history)
            said, interrupted, end = line.speak_stream(deltas, stop, after=ack_thread, first_fix=no_second_greeting)
            ack_thread = None
            history.append({"role": "assistant", "content": (said or "...") + (" [END]" if end and not interrupted else "")
                            + (" (they interrupted me here)" if interrupted else "")})
            if said:
                transcript.append(("JARVIS", said))
                bus.emit("notice", text=f"📞 JARVIS → {name}: {said}")
            if end and not interrupted:
                break
            heard = line.listen(start_timeout=12, abort=stop)
            if not heard:
                if ABORT.is_set():
                    continue          # loop top says goodbye and ends
                if monitor.ended.is_set():
                    outcome = "they hung up"
                    break
                quiet += 1
                if quiet >= 3:
                    outcome = "no response"
                    break
                history.append({"role": "user", "content": "[silence on the line]"})
                continue
            quiet = 0
            # say "mm-hmm" now (within ~0.3 s of them finishing), while the real answer is being written
            options = acks[ack_kind(heard)]
            ack_thread = line.play_async(options[len(transcript) % len(options)])
            transcript.append((name, heard))
            bus.emit("notice", text=f"📞 {name}: {heard}")
            history.append({"role": "user", "content": f"{name}: {heard}"})
        else:
            outcome = "time limit"
    finally:
        time.sleep(0.4)
        if monitor is not None:
            monitor.stop()
        if monitor is None or not monitor.ended.is_set():
            hang_up()
        if line:
            line.close()
        try:
            set_capture_default(prev_mic)
            MIC_FILE.unlink(missing_ok=True)
        except Exception:
            log.exception("restoring the default microphone")
        if muter is not None:
            muter.restore()
        ACTIVE.clear()
        ABORT.clear()
        audiodev.PAUSED.clear()
        bus.emit("call_status", active=False, name=name, state=outcome)
    theirs = [t for who, t in transcript if who == name]
    summary = ""
    if len(theirs) <= 1 and outcome != "done":
        # They never really took part: say so plainly, never guess what they "agreed" to.
        summary = (f"{name} picked up but didn't say anything after that, so I couldn't ask. Nothing was agreed."
                   if theirs else f"I couldn't talk to {name}. Nothing was agreed.")
        if outcome == "cancelled by you":
            summary = "You cut the call. Nothing was agreed."
    elif transcript:
        try:
            convo = "\n".join(f"{who}: {t}" for who, t in transcript)
            summary = _brain(f"Summarise this phone call for {owner} in one or two sentences. Use ONLY what {name} "
                             f"actually said in their own lines. If they didn't clearly agree to something, don't "
                             f"say they did. Never guess. Then say anything {owner} needs to do. Plain spoken English.",
                             [{"role": "user", "content": f"Task was: {goal}\nOutcome: {outcome}\n\n{convo}"}])
        except Exception:
            summary = ""
    CALLS_DIR.mkdir(parents=True, exist_ok=True)
    f = CALLS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{re.sub(r'[^\w-]+', '-', name)}.json"
    f.write_text(json.dumps({"name": name, "goal": goal, "outcome": outcome, "summary": summary,
                             "transcript": transcript}, indent=1, ensure_ascii=False), encoding="utf-8")
    return {"outcome": outcome, "summary": summary, "transcript": transcript, "file": str(f)}
