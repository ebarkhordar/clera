"""Tests for the OpenAI-compatible provider's graceful-degradation contract."""

from types import SimpleNamespace

import app.agent.providers.openai_provider as provider_mod
from app.agent.providers.openai_provider import _MAX_ATTEMPTS, OpenAIProvider


def _response(text="hi", input_tokens=4, output_tokens=2):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=input_tokens, completion_tokens=output_tokens),
    )


def _provider_with(on_create):
    provider = OpenAIProvider(api_key="sk-fake")
    provider._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=on_create))
    )
    return provider


def _status_error(status_code):
    exc = RuntimeError(f"{status_code} error")
    exc.status_code = status_code
    return exc


def test_no_configuration_returns_placeholder():
    provider = OpenAIProvider(api_key="", base_url="")
    result = provider.complete(system="s", user="u", model="m")

    assert not provider.live
    assert result.placeholder is True
    assert result.text


def test_successful_completion_reports_usage_and_messages():
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return _response(" reply ", input_tokens=42, output_tokens=7)

    result = _provider_with(create).complete(system="rules", user="hello", model="gpt-test")

    assert result.text == "reply"
    assert result.placeholder is False
    assert (result.input_tokens, result.output_tokens) == (42, 7)
    assert calls[0]["messages"] == [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "hello"},
    ]


def test_empty_completion_degrades_to_placeholder():
    result = _provider_with(lambda **_: _response("  ")).complete("s", "u", "m")
    assert result.placeholder is True


def test_malformed_completion_degrades_to_placeholder():
    result = _provider_with(lambda **_: SimpleNamespace()).complete("s", "u", "m")
    assert result.placeholder is True


def test_non_transient_error_degrades_without_retry():
    calls = {"count": 0}

    def create(**_):
        calls["count"] += 1
        raise _status_error(400)

    result = _provider_with(create).complete("s", "u", "m")
    assert result.placeholder is True
    assert calls["count"] == 1


def test_transient_error_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(provider_mod.time, "sleep", lambda _: None)
    calls = {"count": 0}

    def create(**_):
        calls["count"] += 1
        if calls["count"] < _MAX_ATTEMPTS:
            raise _status_error(429)
        return _response("recovered")

    result = _provider_with(create).complete("s", "u", "m")
    assert result.text == "recovered"
    assert calls["count"] == _MAX_ATTEMPTS


def test_transient_error_exhaustion_degrades(monkeypatch):
    monkeypatch.setattr(provider_mod.time, "sleep", lambda _: None)
    calls = {"count": 0}

    def create(**_):
        calls["count"] += 1
        raise _status_error(503)

    result = _provider_with(create).complete("s", "u", "m")
    assert result.placeholder is True
    assert calls["count"] == _MAX_ATTEMPTS
