"""Speech to text with faster-whisper, on the GPU when it works and the CPU otherwise."""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")  # Windows without Developer Mode; harmless
os.environ.setdefault("HF_HUB_VERBOSITY", "error")

# Words that help Whisper spell the names you'll say most.
PROMPT = "Antigravity, WhatsApp, Discord, Vercel, GitHub, Chrome, Spotify, YouTube."
_PROMPT_WORDS = {w.lower() for w in PROMPT.replace(",", " ").replace(".", " ").split()}


def echoes_prompt(text: str) -> bool:
    """On noise, Whisper sometimes just repeats its hint list back ("Antigravity, WhatsApp, Google…")."""
    words = [w.strip(".,!?").lower() for w in text.split() if w.strip(".,!?")]
    hits = sum(1 for w in words if w in _PROMPT_WORDS)
    return hits >= 2 and hits >= len([w for w in words if w not in ("jarvis", "hey")]) * 0.5
# Whisper sometimes "hears" these in silence or noise.
HALLUCINATIONS = {"", "you", "thank you", "thank you.", "thanks for watching!", "thanks for watching.", "bye.", "."}


def _add_cuda_dlls() -> None:
    """faster-whisper needs cuBLAS and cuDNN; they come as pip packages under site-packages/nvidia."""
    spec = importlib.util.find_spec("nvidia")
    if not spec or not spec.submodule_search_locations:
        return
    for base in spec.submodule_search_locations:
        for sub in ("cublas", "cudnn", "cuda_nvrtc"):
            bin_dir = Path(base) / sub / "bin"
            if bin_dir.is_dir():
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


class Transcriber:
    def __init__(self, model: str = "large-v3-turbo", device: str = "auto", cpu_model: str = "small.en"):
        from faster_whisper import WhisperModel
        self.device = "cpu"
        if device in ("auto", "cuda"):
            try:
                _add_cuda_dlls()
                self.model = _load(WhisperModel, model, device="cuda", compute_type="float16")
                self._run(np.zeros(SILENCE_SAMPLES, dtype=np.float32))  # loads cuDNN now, not mid-request
                self.device, self.name = "cuda", model
                return
            except Exception as e:  # missing/old driver, out of VRAM...
                if device == "cuda":
                    raise
                log.warning("GPU speech recognition unavailable (%s); using the CPU", e)
        self.model = _load(WhisperModel, cpu_model, device="cpu", compute_type="int8")
        self.name = cpu_model

    def _run(self, audio: np.ndarray):
        segments, _ = self.model.transcribe(audio, language="en", beam_size=1, initial_prompt=PROMPT,
                                            condition_on_previous_text=False, vad_filter=False)
        return list(segments)

    def transcribe(self, audio: np.ndarray) -> str:
        segments = [s for s in self._run(audio) if s.no_speech_prob < 0.6]
        text = " ".join(s.text.strip() for s in segments).strip()
        return "" if text.lower() in HALLUCINATIONS or echoes_prompt(text) else text


SILENCE_SAMPLES = 16_000


def _load(cls, name: str, **kw):
    """Use the downloaded model without asking the internet first (fast, works offline); download if missing."""
    try:
        return cls(name, local_files_only=True, **kw)
    except Exception:
        return cls(name, **kw)
