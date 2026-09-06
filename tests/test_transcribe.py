"""Regression tests for optional local voice transcription backends."""

from types import SimpleNamespace

import app.agent.transcribe as transcribe_mod


def test_faster_whisper_is_available_when_mlx_is_missing(monkeypatch):
    monkeypatch.setattr(transcribe_mod, "_load_mlx_whisper", lambda: None)
    monkeypatch.setattr(transcribe_mod, "_load_faster_whisper_model", lambda: object)

    assert transcribe_mod.available() is True


def test_faster_whisper_transcribes_segments_and_reuses_model(monkeypatch, tmp_path):
    instances = []

    class FakeModel:
        def __init__(self, model_name, **kwargs):
            instances.append((model_name, kwargs))

        def transcribe(self, path):
            return iter(
                [SimpleNamespace(text=" سلام "), SimpleNamespace(text="world")]
            ), SimpleNamespace()

    monkeypatch.setattr(transcribe_mod, "_load_mlx_whisper", lambda: None)
    monkeypatch.setattr(transcribe_mod, "_load_faster_whisper_model", lambda: FakeModel)
    transcribe_mod._faster_whisper_model.cache_clear()

    audio_path = tmp_path / "voice.oga"
    audio_path.write_bytes(b"test fixture")

    assert transcribe_mod.transcribe(str(audio_path)) == "سلام world"
    assert transcribe_mod.transcribe(str(audio_path)) == "سلام world"
    assert instances == [("large-v3", {"device": "auto", "compute_type": "default"})]


def test_transcribe_returns_none_without_optional_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(transcribe_mod, "_load_mlx_whisper", lambda: None)
    monkeypatch.setattr(transcribe_mod, "_load_faster_whisper_model", lambda: None)
    transcribe_mod._faster_whisper_model.cache_clear()

    audio_path = tmp_path / "voice.oga"
    audio_path.write_bytes(b"test fixture")

    assert transcribe_mod.available() is False
    assert transcribe_mod.transcribe(str(audio_path)) is None
