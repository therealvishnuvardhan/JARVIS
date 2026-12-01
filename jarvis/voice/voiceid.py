"""Voice ID: JARVIS only obeys voices it knows.

Each person is enrolled once (python -m jarvis --enroll NAME): they read a few sentences and JARVIS
stores an average "voiceprint" (a 256-number embedding from a WeSpeaker model). Every spoken request
is compared with the stored voiceprints; the closest match above the threshold says who is talking.

Roles decide what each person may do:
  owner    everything (the first person enrolled)
  trusted  everything except PIN-protected (VERIFY) actions
  guest    only SAFE actions: no closing apps, power, sending...
"""

from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from jarvis.config import DATA_DIR

log = logging.getLogger(__name__)

MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
             "wespeaker_en_voxceleb_resnet34_LM.onnx")
MODEL_PATH = DATA_DIR / "models" / "wespeaker_en_voxceleb_resnet34_LM.onnx"
VOICES_DIR = DATA_DIR / "voices"
ROLES = ("owner", "trusted", "guest")
MIN_SECONDS = 1.0  # shorter clips ("yes") don't carry enough voice to identify reliably
IMPOSTORS_FILE = VOICES_DIR / "_others.npy"   # voices known not to be you (JARVIS's echo, videos, TV)
MAX_IMPOSTORS = 300
IMPOSTOR_MARGIN = 0.02  # you must match yourself at least this much better than the closest "other" voices

ENROLL_SENTENCES = [
    "Hey Jarvis, what's on my schedule for today?",
    "Open my code editor and start a new project for me.",
    "The quick brown fox jumps over the lazy dog near the river bank.",
    "Please set the volume to forty percent and dim the screen a little.",
    "I'd like to order something to eat, maybe pizza or biryani tonight.",
    "Remind me to call my friend tomorrow evening at seven o'clock.",
]


@dataclass
class Match:
    name: str | None    # None = unknown voice
    role: str | None
    score: float        # cosine similarity to the best match (0-1)
    checked: bool = True  # False when the clip was too short to check


class VoiceID:
    def __init__(self, threshold: float = 0.5, margin: float = IMPOSTOR_MARGIN, method: str = "raw") -> None:
        self.margin = margin
        self.method = method   # raw | centered (set by --voice-calibrate)
        self.last_others = -1.0
        import sherpa_onnx
        if not MODEL_PATH.exists():
            MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
            log.info("downloading the voice ID model")
            urllib.request.urlretrieve(MODEL_URL, MODEL_PATH)
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(MODEL_PATH), num_threads=2)
        self._ex = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        self.threshold = threshold
        self.profiles: dict[str, dict] = {}
        self._impostors = np.load(IMPOSTORS_FILE) if IMPOSTORS_FILE.exists() else None
        self.reload()

    # ------------------------------------------------------------ voiceprints

    def embed(self, audio: np.ndarray) -> np.ndarray:
        """Float32 16 kHz audio -> unit-length voiceprint."""
        st = self._ex.create_stream()
        st.accept_waveform(16_000, audio.astype(np.float32))
        st.input_finished()
        v = np.array(self._ex.compute(st), dtype=np.float32)
        return v / (np.linalg.norm(v) + 1e-9)

    def identify(self, audio: np.ndarray) -> Match:
        """Who is talking. A voice must match an enrolled person above the threshold AND clearly better than
        the 'everyone else' voices heard through this mic (JARVIS's own voice, videos, other people)."""
        if len(audio) / 16_000 < MIN_SECONDS:
            return Match(None, None, 0.0, checked=False)
        v = self.embed(audio)
        imp = getattr(self, "_impostors", None)
        centered = getattr(self, "method", "raw") == "centered" and imp is not None and len(imp) >= 5
        if centered:  # remove what every voice through this mic has in common ("mic colour")
            mu = imp.mean(axis=0)
            unit = lambda x: (x - mu) / (np.linalg.norm(x - mu) + 1e-9)  # noqa: E731
            vv = unit(v)
        best, score = None, -1.0
        for name, p in self.profiles.items():
            s = float(np.dot(vv, unit(p["vec"]))) if centered else float(np.dot(v, p["vec"]))
            if s > score:
                best, score = name, s
        others = -1.0 if centered else self.impostor_score(v)
        self.last_others = others
        if best is not None and score >= self.threshold and score - others >= self.margin:
            return Match(best, self.profiles[best]["role"], score)
        return Match(None, None, max(score, 0.0))

    # ------------------------------------------------------------ "everyone else" (impostor) voices

    def impostor_score(self, v: np.ndarray) -> float:
        """How much this voice resembles the voices known NOT to be enrolled people (mean of the 5 closest)."""
        imp = getattr(self, "_impostors", None)
        if imp is None or not len(imp):
            return -1.0
        sims = imp @ v
        return float(np.sort(sims)[-3:].mean())

    def add_impostor(self, audio: np.ndarray) -> None:
        """Remember a voice that is definitely not an enrolled person (e.g. JARVIS's own voice via the mic)."""
        if len(audio) / 16_000 < 1.5:
            return
        v = self.embed(audio)[None, :]
        imp = getattr(self, "_impostors", None)
        self._impostors = v if imp is None else np.vstack([imp, v])[-MAX_IMPOSTORS:]
        try:
            IMPOSTORS_FILE.parent.mkdir(parents=True, exist_ok=True)
            np.save(IMPOSTORS_FILE, self._impostors)
        except OSError:
            pass

    # ------------------------------------------------------------ profiles on disk

    @property
    def enabled(self) -> bool:
        return bool(self.profiles)

    def owner(self) -> str | None:
        return next((n for n, p in self.profiles.items() if p["role"] == "owner"), None)

    def reload(self) -> None:
        self.profiles = load_profiles()

    def enroll(self, name: str, clips: list[np.ndarray], role: str) -> float:
        """Save a voiceprint from several clips. Returns how consistent the clips were (0-1)."""
        vecs = [self.embed(c) for c in clips]
        mean = np.mean(vecs, axis=0)
        mean /= np.linalg.norm(mean)
        consistency = float(np.mean([np.dot(v, mean) for v in vecs]))
        save_profile(name, mean, role)
        self.reload()
        return consistency


def _key(name: str) -> str:
    return "".join(c for c in name.lower().strip() if c.isalnum() or c in "-_") or "voice"


def load_profiles() -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not VOICES_DIR.is_dir():
        return out
    for meta in VOICES_DIR.glob("*.json"):
        vec = meta.with_suffix(".npy")
        if vec.exists():
            info = json.loads(meta.read_text(encoding="utf-8"))
            out[info["name"]] = {"role": info["role"], "vec": np.load(vec)}
    return out


def save_profile(name: str, vec: np.ndarray, role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    k = _key(name)
    np.save(VOICES_DIR / f"{k}.npy", vec)
    (VOICES_DIR / f"{k}.json").write_text(json.dumps({"name": name, "role": role}), encoding="utf-8")


def remove_profile(name: str) -> bool:
    k = _key(name)
    found = False
    for ext in (".npy", ".json"):
        p = VOICES_DIR / f"{k}{ext}"
        if p.exists():
            p.unlink()
            found = True
    return found
