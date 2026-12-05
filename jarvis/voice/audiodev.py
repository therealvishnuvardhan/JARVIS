"""Follow the Windows default speaker and mic. Plug in headphones (or a headset, or Bluetooth buds) and JARVIS
switches to them within a couple of seconds; unplug them and it goes back to the laptop speakers.

PortAudio (under sounddevice) only reads the device list when it starts, so on a change we close every stream,
restart PortAudio, and reopen the streams on the new default devices."""

from __future__ import annotations

import logging
import threading
import time
from typing import Protocol

import sounddevice as sd

log = logging.getLogger(__name__)

AUDIO_LOCK = threading.RLock()   # held while a stream is opened/written, and for the whole switch-over

# Virtual devices are for routing audio between apps (AI calls use VB-CABLE); JARVIS must never talk or listen
# through one itself, even if Windows makes one the default (the VB-CABLE installer does exactly that).
import re as _re
VIRTUAL = _re.compile(r"cable|vb-audio|voicemeeter|virtual|stereo mix|what u hear", _re.I)


def _endpoints():
    import warnings
    from pycaw.pycaw import AudioUtilities
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return [(str(d.id), d.FriendlyName or "", str(d.state)) for d in AudioUtilities.GetAllDevices()]


def real_endpoint(flow: int) -> tuple[str, str]:
    """(Windows id, name) of the device JARVIS should use: the Windows default unless that's virtual, then the
    'communications' default, then any active real device. flow 0 = speaker, 1 = microphone."""
    import comtypes
    from pycaw.constants import CLSID_MMDeviceEnumerator
    from pycaw.pycaw import IMMDeviceEnumerator
    names = {i: n for i, n, _ in _endpoints()}
    e = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    for role in (0, 2):
        try:
            i = e.GetDefaultAudioEndpoint(flow, role).GetId()
        except Exception:
            continue
        if not VIRTUAL.search(names.get(i, "")):
            return i, names.get(i, "")
    prefix = "{0.0.1." if flow else "{0.0.0."
    for i, n, st in _endpoints():
        if i.startswith(prefix) and "Active" in st and not VIRTUAL.search(n):
            return i, n
    return "", ""


def _pa_index(name: str, output: bool) -> int | None:
    """PortAudio's index for a Windows device name (MME shortens names to 31 characters)."""
    if not name:
        return None
    apis = {i: a["name"] for i, a in enumerate(sd.query_hostapis())}
    best = None
    for idx, d in enumerate(sd.query_devices()):
        if (d["max_output_channels"] if output else d["max_input_channels"]) <= 0:
            continue
        pa = d["name"].strip()
        if name.startswith(pa) or pa.startswith(name[:28]):
            if "MME" in apis.get(d["hostapi"], ""):
                return idx
            best = best if best is not None else idx
    return best


def pick_output() -> int | None:
    """Device for JARVIS's voice: None (= Windows default) unless the default is virtual."""
    try:
        if not VIRTUAL.search(sd.query_devices(kind="output")["name"]):
            return None
        return _pa_index(real_endpoint(0)[1], True)
    except Exception:
        return None


def pick_input() -> int | None:
    """Microphone for JARVIS: None (= Windows default) unless the default is virtual."""
    try:
        if not VIRTUAL.search(sd.query_devices(kind="input")["name"]):
            return None
        return _pa_index(real_endpoint(1)[1], False)
    except Exception:
        return None


class AudioUser(Protocol):
    def close_audio(self) -> None: ...
    def reopen_audio(self) -> None: ...


def default_ids() -> tuple[str, str]:
    """IDs of the current Windows default playback and recording devices ('' if unknown)."""
    from pycaw.constants import CLSID_MMDeviceEnumerator
    from pycaw.pycaw import IMMDeviceEnumerator
    import comtypes
    enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    ids = []
    for flow in (0, 1):   # eRender, eCapture
        try:
            ids.append(enum.GetDefaultAudioEndpoint(flow, 1).GetId())   # eMultimedia
        except Exception:
            ids.append("")
    return ids[0], ids[1]


def switch(users: list[AudioUser]) -> None:
    """Reopen all audio on the current default devices."""
    with AUDIO_LOCK:
        for u in users:
            try:
                u.close_audio()
            except Exception:
                log.exception("closing audio failed")
        try:
            sd.stop()
        except Exception:
            pass
        sd._terminate()
        sd._initialize()
        for u in users:
            try:
                u.reopen_audio()
            except Exception:
                log.exception("reopening audio failed")


USERS: list[AudioUser] = []   # every open audio stream owner (mic, speaker), for recover()
PAUSED = threading.Event()    # set while JARVIS itself changes the default devices (AI phone calls)


def recover() -> None:
    """After an audio error: restart PortAudio and reopen everything on the current default devices."""
    if USERS:
        switch(USERS)
    else:
        with AUDIO_LOCK:
            sd._terminate()
            sd._initialize()


class DeviceWatcher:
    def __init__(self, users: list[AudioUser], every: float = 2.0, on_change=None) -> None:
        self.users, self.every, self.on_change = users, every, on_change
        USERS[:] = users
        threading.Thread(target=self._run, daemon=True, name="audio-devices").start()

    def _run(self) -> None:
        import pythoncom
        pythoncom.CoInitialize()
        try:
            last = default_ids()
        except Exception:
            log.exception("can't read the Windows audio devices; not following device changes")
            return
        while True:
            time.sleep(self.every)
            try:
                now = default_ids()
            except Exception:
                continue
            if PAUSED.is_set():   # a deliberate, temporary switch (a call): don't follow it
                last = now
                continue
            if now != last and all(now):
                time.sleep(0.8)   # let Windows finish bringing the new device up
                log.info("audio device changed (%s), switching", "speaker" if now[0] != last[0] else "mic")
                switch(self.users)
                last = default_ids()
                if self.on_change:
                    self.on_change()
