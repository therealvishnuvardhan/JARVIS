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


class DeviceWatcher:
    def __init__(self, users: list[AudioUser], every: float = 2.0, on_change=None) -> None:
        self.users, self.every, self.on_change = users, every, on_change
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
            if now != last and all(now):
                time.sleep(0.8)   # let Windows finish bringing the new device up
                log.info("audio device changed (%s), switching", "speaker" if now[0] != last[0] else "mic")
                switch(self.users)
                last = default_ids()
                if self.on_change:
                    self.on_change()
