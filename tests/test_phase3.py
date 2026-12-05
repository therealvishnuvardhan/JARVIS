"""Phase 3: clap detection, voice ID profiles and role-based permissions."""

import numpy as np
import pytest

from jarvis.brain.permissions import PermissionGate
from jarvis.tools.registry import Tier, tool
from jarvis.voice import voiceid
from jarvis.voice.clap import ClapDetector

SR = 16_000
rng = np.random.default_rng(7)


def clap(level=0.4):
    t = np.arange(int(0.12 * SR)) / SR
    return rng.normal(0, 1, len(t)) * np.exp(-t / 0.012) * 32767 * level


def room(s):
    return rng.normal(0, 80, int(s * SR))


def detections(audio):
    d = ClapDetector()
    a = np.clip(audio, -32768, 32767).astype(np.int16)
    return sum(d.feed(a[i:i + 1280]) for i in range(0, len(a) - 1280, 1280))


def test_double_clap_wakes():
    assert detections(np.concatenate([room(1), clap(), room(.3), clap(), room(1)])) == 1


def test_single_or_slow_claps_dont_wake():
    assert detections(np.concatenate([room(1), clap(), room(2)])) == 0
    assert detections(np.concatenate([room(1), clap(), room(2), clap(), room(1)])) == 0


def test_steady_loud_sound_doesnt_wake():
    t = np.arange(3 * SR) / SR
    hum = np.sin(2 * np.pi * 220 * t) * 12000  # a loud, sustained tone (like a vowel)
    assert detections(np.concatenate([room(.5), hum, room(.5)])) == 0


# ------------------------------------------------------------ voice profiles

@pytest.fixture
def voices_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(voiceid, "VOICES_DIR", tmp_path / "voices")
    return tmp_path / "voices"


class FakeVID(voiceid.VoiceID):
    """VoiceID without the model: the 'audio' is already a voiceprint."""
    def __init__(self, threshold=0.55):
        self.threshold, self.margin, self.last_others = threshold, voiceid.IMPOSTOR_MARGIN, -1.0
        self.model = self.wanted = "wespeaker"
        self._fixed_threshold = threshold
        self.reload()

    def enroll_models(self):
        return [self.model]

    def embed(self, audio):
        v = np.asarray(audio[:4], dtype=np.float32)
        return v / np.linalg.norm(v)


def clip(vec, seconds=2.0):
    a = np.zeros(int(seconds * SR), dtype=np.float32)
    a[:4] = vec
    return a


def test_enroll_identify_and_forget(voices_dir):
    vid = FakeVID()
    assert not vid.enabled
    vid.enroll("Vishnu", [clip([1, 0, 0, 0]), clip([0.9, 0.1, 0, 0])], "owner")
    vid.enroll("Ravi", [clip([0, 1, 0, 0])], "guest")
    assert vid.owner() == "Vishnu"

    m = vid.identify(clip([1, 0.05, 0, 0]))
    assert (m.name, m.role, m.checked) == ("Vishnu", "owner", True)
    assert vid.identify(clip([0, 0.95, 0.1, 0])).name == "Ravi"
    stranger = vid.identify(clip([0, 0, 1, 0]))
    assert stranger.name is None and stranger.checked
    assert not vid.identify(clip([1, 0, 0, 0], seconds=0.5)).checked  # too short to judge

    assert voiceid.remove_profile("ravi")
    vid.reload()
    assert list(vid.profiles) == ["Vishnu"]


def test_other_voices_block_lookalikes(voices_dir, monkeypatch):
    monkeypatch.setattr(voiceid, "IMPOSTORS_FILE", voices_dir.parent / "others.npy")
    vid = FakeVID(threshold=0.6)
    vid._impostors = None
    vid.enroll("Vishnu", [clip([1, 0, 0, 0])], "owner")
    lookalike = clip([0.8, 0.6, 0, 0])                      # e.g. JARVIS's own voice through the laptop mic (0.8)
    assert vid.identify(lookalike).name == "Vishnu"         # before: wrongly accepted
    vid.add_impostor(lookalike)
    assert vid.identify(lookalike).name is None             # now it's known as "not you"
    assert vid.identify(clip([0.95, -0.2, 0.2, 0])).name == "Vishnu"   # the real you still passes


def test_bad_role_rejected(voices_dir):
    with pytest.raises(ValueError):
        voiceid.save_profile("x", np.ones(4), "admin")


# ------------------------------------------------------------ roles in the permission gate

@tool(tier=Tier.CONFIRM, confirm="Close {name}")
def _close_thing(name: str) -> str:
    """Close a thing.

    Args:
        name: Thing to close.
    """
    return "closed"


@tool(tier=Tier.VERIFY, confirm="Pay {amount}")
def _pay(amount: int) -> str:
    """Pay.

    Args:
        amount: How much.
    """
    return "paid"


@tool()
def _hello() -> str:
    """Say hello."""
    return "hi"


def test_roles_limit_actions(monkeypatch):
    from jarvis.brain import permissions
    from jarvis.tools.registry import get_tool
    monkeypatch.setattr(permissions, "pin_is_set", lambda: True)
    monkeypatch.setattr(permissions, "check_pin", lambda pin: pin == "1234")
    gate = PermissionGate(confirm=lambda a: True, ask_pin=lambda: "1234")
    close, pay, hello = get_tool("_close_thing"), get_tool("_pay"), get_tool("_hello")

    assert gate.check(close, {"name": "x"})[0] and gate.check(pay, {"amount": 5})[0]  # owner: all

    gate.role, gate.speaker = "trusted", "Ravi"
    assert gate.check(close, {"name": "x"})[0]
    ok, why = gate.check(pay, {"amount": 5})
    assert not ok and "owner" in why

    gate.role = "guest"
    assert gate.check(hello, {})[0]
    ok, why = gate.check(close, {"name": "x"})
    assert not ok and "guest" in why


def test_voiceprints_are_kept_per_model(voices_dir):
    """A print made by one model is meaningless to another: each model has its own file, plus the clips."""
    vid = FakeVID()
    vid.enroll("Vishnu", [clip([1, 0, 0, 0]), clip([0.9, 0.1, 0, 0])], "owner")
    assert "Vishnu" in voiceid.load_profiles("wespeaker")
    assert voiceid.load_profiles("campplus") == {}          # not enrolled for the new model yet
    assert (voices_dir / "vishnu.clips.npz").exists()       # kept, so a new model can be enrolled from them
    assert voiceid.load_profiles("wespeaker")["Vishnu"]["threshold"] is not None
    assert voiceid.remove_profile("Vishnu")
    assert not (voices_dir / "vishnu.clips.npz").exists()
