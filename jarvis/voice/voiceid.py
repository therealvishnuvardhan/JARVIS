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

_BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
# Speaker-recognition models. Tested on 13 different voices: wespeaker let some strangers score as high as the
# same person (0.86); CAM++ keeps them far apart (strangers <= 0.67, same person >= 0.80) and is the default.
MODELS = {
    "wespeaker": "wespeaker_en_voxceleb_resnet34_LM.onnx",
    "campplus": "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
}
DEFAULT_MODEL = "campplus"
DEFAULT_THRESHOLD = {"wespeaker": 0.62, "campplus": 0.5}
MODEL_URL = _BASE + MODELS["wespeaker"]
MODEL_PATH = DATA_DIR / "models" / MODELS["wespeaker"]
VOICES_DIR = DATA_DIR / "voices"
ROLES = ("owner", "trusted", "guest")
MIN_SECONDS = 1.0  # shorter clips ("yes") don't carry enough voice to identify reliably
IMPOSTORS_FILE = VOICES_DIR / "_others.npy"   # voices known not to be you (JARVIS's echo, videos, TV)


def _suffix(model: str) -> str:
    """Voiceprints only make sense for the model that made them: wespeaker keeps the original file names."""
    return ".npy" if model == "wespeaker" else f".{model}.npy"


def impostors_file(model: str) -> Path:
    return VOICES_DIR / f"_others{_suffix(model)}"


def model_path(model: str) -> Path:
    return DATA_DIR / "models" / MODELS[model]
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
    def __init__(self, threshold: float | None = 0.5, margin: float = IMPOSTOR_MARGIN, method: str = "raw",
                 model: str = DEFAULT_MODEL) -> None:
        """threshold None = use the one calibrated at enrollment (or the model's default)."""
        self.margin = margin
        self.method = method   # raw | centered (set by --voice-calibrate)
        self.last_others = -1.0
        self.wanted = model if model in MODELS else DEFAULT_MODEL
        self.model = self.wanted
        # Not re-enrolled for the better model yet? Keep using the old voiceprints until they are.
        if not load_profiles(self.model) and load_profiles("wespeaker"):
            log.warning("voice ID: no %s voiceprint yet, using the old model until you re-enroll", self.model)
            self.model = "wespeaker"
        self._ex = _extractor(self.model)
        self._fixed_threshold = threshold
        self.threshold = threshold if threshold is not None else DEFAULT_THRESHOLD[self.model]
        self.profiles: dict[str, dict] = {}
        f = impostors_file(self.model)
        self._impostors = np.load(f) if f.exists() else None
        if self.model != "wespeaker":
            self.margin = max(margin, 0.0)
        self.reload()

    def enroll_models(self) -> list[str]:
        return list(MODELS)

    @property
    def needs_reenroll(self) -> bool:
        return self.model != self.wanted

    # ------------------------------------------------------------ voiceprints

    def embed(self, audio: np.ndarray) -> np.ndarray:
        """Float32 16 kHz audio -> unit-length voiceprint."""
        return _embed(self._ex, audio)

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
            VOICES_DIR.mkdir(parents=True, exist_ok=True)
            np.save(impostors_file(self.model), self._impostors)
        except OSError:
            pass

    # ------------------------------------------------------------ profiles on disk

    @property
    def enabled(self) -> bool:
        return bool(self.profiles)

    def owner(self) -> str | None:
        return next((n for n, p in self.profiles.items() if p["role"] == "owner"), None)

    def reload(self) -> None:
        self.profiles = load_profiles(self.model)
        if self._fixed_threshold is None:   # calibrated from the owner's own enrollment clips
            th = [p["threshold"] for p in self.profiles.values() if p.get("threshold")]
            self.threshold = min(th) if th else DEFAULT_THRESHOLD[self.model]

    def enroll(self, name: str, clips: list[np.ndarray], role: str) -> float:
        """Save voiceprints (for every model, so switching models never needs re-enrolling) plus the clips.
        Returns how consistent the clips were (0-1) with the model in use."""
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(VOICES_DIR / f"{_key(name)}.clips.npz", *[c.astype(np.float32) for c in clips])
        consistency, thresholds = 0.0, {}
        for model in self.enroll_models():
            if model == self.model:
                vecs = [self.embed(c) for c in clips]
            else:
                ex = _extractor(model)
                vecs = [_embed(ex, c) for c in clips]
            mean = np.mean(vecs, axis=0)
            mean /= np.linalg.norm(mean)
            # how well each clip matches a print made from the OTHER clips: a fair guess at future scores
            loo = []
            for i in range(len(vecs) if len(vecs) > 1 else 0):
                rest = np.mean([v for j, v in enumerate(vecs) if j != i], axis=0)
                loo.append(float(np.dot(vecs[i], rest / np.linalg.norm(rest))))
            base = DEFAULT_THRESHOLD[model]
            thresholds[model] = round(float(np.clip(min(loo) - 0.15, base - 0.1, base + 0.1)), 2) if loo else base
            save_profile(name, mean, role, model, thresholds[model])
            if model == self.wanted:
                consistency = float(np.mean([np.dot(v, mean) for v in vecs]))
        if self.model != self.wanted:   # now there is a print for the better model: switch to it
            self.model = self.wanted
            self._ex = _extractor(self.model)
            f = impostors_file(self.model)
            self._impostors = np.load(f) if f.exists() else None
            self.margin = max(self.margin, 0.0)
        self.reload()
        return consistency


def _extractor(model: str):
    import sherpa_onnx
    path = model_path(model)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        log.info("downloading the voice ID model %s", model)
        urllib.request.urlretrieve(_BASE + MODELS[model], path)
    return sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=2))


def _embed(ex, audio: np.ndarray) -> np.ndarray:
    st = ex.create_stream()
    st.accept_waveform(16_000, audio.astype(np.float32))
    st.input_finished()
    v = np.array(ex.compute(st), dtype=np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def _key(name: str) -> str:
    return "".join(c for c in name.lower().strip() if c.isalnum() or c in "-_") or "voice"


def load_profiles(model: str = "wespeaker") -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not VOICES_DIR.is_dir():
        return out
    for meta in VOICES_DIR.glob("*.json"):
        vec = VOICES_DIR / f"{meta.stem}{_suffix(model)}"
        if vec.exists():
            info = json.loads(meta.read_text(encoding="utf-8"))
            out[info["name"]] = {"role": info["role"], "vec": np.load(vec),
                                 "threshold": (info.get("thresholds") or {}).get(model)}
    return out


def save_profile(name: str, vec: np.ndarray, role: str, model: str = "wespeaker",
                 threshold: float | None = None) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    k = _key(name)
    np.save(VOICES_DIR / f"{k}{_suffix(model)}", vec)
    meta = VOICES_DIR / f"{k}.json"
    info = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
    info.update(name=name, role=role)
    if threshold is not None:
        info.setdefault("thresholds", {})[model] = threshold
    meta.write_text(json.dumps(info), encoding="utf-8")


def remove_profile(name: str) -> bool:
    k = _key(name)
    found = False
    for p in [VOICES_DIR / f"{k}{_suffix(m)}" for m in MODELS] + [VOICES_DIR / f"{k}.json",
                                                                  VOICES_DIR / f"{k}.clips.npz"]:
        if p.exists():
            p.unlink()
            found = True
    return found
