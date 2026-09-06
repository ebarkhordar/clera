"""Voice-note transcription (local, no API key).

Uses mlx-whisper on Apple Silicon. Telegram voice notes are OGG/Opus; whisper's
loader shells out to ffmpeg, which may not be installed, so we fall back to
decoding with soundfile + resampling with scipy (both pure pip installs).

The model is fetched from Hugging Face on first use and cached locally.
Transcription is CPU/GPU-bound and blocking — call it via ``asyncio.to_thread``.
Returns None when transcription is unavailable or fails; callers must treat a
missing transcript as "we could not read this message", never as silence.
"""

from __future__ import annotations

import logging
import shutil
from functools import lru_cache
from threading import Lock

from app.config import settings

log = logging.getLogger(__name__)

_SAMPLE_RATE = 16_000  # whisper's expected input
_faster_whisper_model_lock = Lock()


def _load_mlx_whisper():
    try:
        import mlx_whisper  # noqa: F401
    except (ImportError, OSError):
        return None
    return mlx_whisper


def _load_faster_whisper_model():
    try:
        from faster_whisper import WhisperModel
    except (ImportError, OSError):
        return None
    return WhisperModel


@lru_cache(maxsize=1)
def _faster_whisper_model(model_name: str):
    model_class = _load_faster_whisper_model()
    if model_class is None:
        return None
    return model_class(model_name, device="auto", compute_type="default")


def available() -> bool:
    """Return whether an optional local transcription backend is installed."""
    return _load_mlx_whisper() is not None or _load_faster_whisper_model() is not None


def _load_audio(path: str):
    """Decode an audio file to 16 kHz mono float32 without requiring ffmpeg."""
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly

    data, rate = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if rate != _SAMPLE_RATE:
        mono = resample_poly(mono, _SAMPLE_RATE, rate).astype(np.float32)
    return mono


def transcribe(path: str) -> str | None:
    """Transcribe an audio file to text. None if unsupported or failed."""
    try:
        mlx_whisper = _load_mlx_whisper()
        if mlx_whisper is not None:
            # Prefer whisper's own loader when ffmpeg exists (handles any codec);
            # otherwise decode ourselves via soundfile.
            audio = path if shutil.which("ffmpeg") else _load_audio(path)
            result = mlx_whisper.transcribe(audio, path_or_hf_repo=settings.whisper_model)
            text = (result.get("text") or "").strip()
            return text or None

        # Multiple Telegram updates can enter asyncio.to_thread concurrently;
        # serialize first-use construction so they cannot load duplicate models.
        with _faster_whisper_model_lock:
            model = _faster_whisper_model(settings.faster_whisper_model)
        if model is None:
            log.warning("No local transcription backend is installed; cannot transcribe %s", path)
            return None

        # faster-whisper yields segments lazily; consuming the iterator is what
        # performs inference. Keep the model cached so each voice note does not
        # reload several gigabytes of weights.
        segments, _ = model.transcribe(path)
        text = " ".join(segment.text.strip() for segment in segments if segment.text).strip()
        return text or None
    except Exception:
        log.exception("Transcription failed for %s", path)
        return None
