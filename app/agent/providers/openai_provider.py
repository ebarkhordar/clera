"""OpenAI-compatible provider with the same safe fallback contract as Anthropic."""

from __future__ import annotations

import logging
import time

from app.agent.providers.base import Completion
from app.config import settings

log = logging.getLogger(__name__)

_MAX_TOKENS = 300
_MAX_ATTEMPTS = 3
_BACKOFF_BASE_S = 0.5
_TRANSIENT_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504})
_PLACEHOLDER_TEXT = "Thanks for your message! I've received it and will get back to you shortly."


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _is_transient(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS
    name = type(exc).__name__
    return "Connection" in name or "Timeout" in name


def _placeholder(model: str, system: str, user: str) -> Completion:
    return Completion(
        text=_PLACEHOLDER_TEXT,
        model=model,
        input_tokens=_estimate_tokens(system + user),
        output_tokens=_estimate_tokens(_PLACEHOLDER_TEXT),
        placeholder=True,
    )


class OpenAIProvider:
    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        self._api_key = api_key if api_key is not None else settings.openai_api_key
        self._base_url = base_url if base_url is not None else settings.openai_base_url
        self._client = None
        if self._api_key or self._base_url:
            try:
                from openai import OpenAI

                kwargs = {"api_key": self._api_key or "not-needed"}
                if self._base_url:
                    kwargs["base_url"] = self._base_url
                self._client = OpenAI(**kwargs)
            except Exception:  # pragma: no cover - optional dependency or invalid config
                self._client = None

    @property
    def live(self) -> bool:
        return self._client is not None

    def complete(self, system: str, user: str, model: str) -> Completion:
        if self._client is None:
            return _placeholder(model, system, user)

        response = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = self._client.chat.completions.create(
                    model=model,
                    max_tokens=_MAX_TOKENS,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                )
                break
            except Exception as exc:
                if not (_is_transient(exc) and attempt + 1 < _MAX_ATTEMPTS):
                    log.warning(
                        "OpenAI-compatible API call failed; escalating to owner", exc_info=True
                    )
                    return _placeholder(model, system, user)
                delay = _BACKOFF_BASE_S * 2**attempt
                log.warning(
                    "OpenAI-compatible API call failed (attempt %d/%d), retrying in %.1fs: %s",
                    attempt + 1,
                    _MAX_ATTEMPTS,
                    delay,
                    exc,
                )
                time.sleep(delay)

        choices = getattr(response, "choices", None) or []
        message = getattr(choices[0], "message", None) if choices else None
        text = (getattr(message, "content", None) or "").strip()
        if not text:
            log.warning("OpenAI-compatible API returned no text; escalating to owner")
            return _placeholder(model, system, user)

        usage = getattr(response, "usage", None)
        return Completion(
            text=text,
            model=model,
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
            placeholder=False,
        )
