"""Minimal OpenAI-compatible chat-completions transport for advisory AI research."""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from ..security import Secret
from .analyst import AIUnavailable
from .http_errors import provider_error

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_RESPONSE_BYTES = 1_048_576


class OpenAICompatibleProvider:
    """Call an explicitly configured OpenAI-compatible HTTPS endpoint."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: Secret,
        *,
        timeout: float = 20.0,
        max_output_tokens: int | None = None,
        context_window_tokens: int = 32_768,
    ) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS:
            pass
        elif parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("AI endpoint must use HTTPS (HTTP is allowed only on loopback)")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("AI endpoint must not embed credentials, query, or fragment")
        if not isinstance(model, str) or not model.strip() or len(model) > 128:
            raise ValueError("AI model must be a non-empty name of at most 128 characters")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                or not 1 <= timeout <= 120:
            raise ValueError("AI timeout must be between 1 and 120 seconds")
        if not isinstance(api_key, Secret):
            raise TypeError("AI API key must be provided as a Secret")
        if max_output_tokens is not None and (
                isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int)
                or not 1 <= max_output_tokens <= 32_768):
            raise ValueError("AI max output tokens must be from 1 to 32768")
        if isinstance(context_window_tokens, bool) or not isinstance(context_window_tokens, int) \
                or not 1 <= context_window_tokens <= 1_048_576:
            raise ValueError("AI context window tokens must be from 1 to 1048576")

        self.name = "openai_compatible"
        self._openai = parsed.hostname == "api.openai.com"
        self._endpoint = base_url.rstrip("/") + "/chat/completions"
        self._model = model.strip()
        self._api_key = api_key
        self._timeout = float(timeout)
        self._max_output_tokens = max_output_tokens if max_output_tokens is not None else 4096
        self._context_window_tokens = context_window_tokens
        if self._max_output_tokens >= context_window_tokens:
            raise ValueError("AI output budget must be smaller than the context window")
        self._structured_outputs = self._openai
        self._local = parsed.hostname in _LOCAL_HOSTS
        self._models_endpoint = base_url.rstrip("/") + "/models"
        self._health_lock = threading.Lock()
        self._health_cache_at = 0.0
        self._health_cache: tuple[bool, str] = (False, "not checked")

    def health_check(self) -> tuple[bool, str]:
        """Check loopback model reachability without exposing endpoint credentials."""
        if not self._local:
            return True, "remote provider reachability is checked on request"
        now = time.monotonic()
        with self._health_lock:
            if now - self._health_cache_at < 10:
                return self._health_cache
            try:
                request = Request(self._models_endpoint, headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {self._api_key.reveal()}"})
                with urlopen(request, timeout=min(2.0, self._timeout)) as response:
                    payload = json.loads(response.read(_MAX_RESPONSE_BYTES + 1).decode("utf-8"))
                models = payload.get("data") if isinstance(payload, dict) else None
                available = {str(row.get("id")) for row in models if isinstance(row, dict)} \
                    if isinstance(models, list) else set()
                if self._model in available:
                    result = (True, "local AI model available")
                else:
                    result = (False, "configured local AI model is not installed")
            except HTTPError as exc:
                result = (False, f"local AI model service returned HTTP {exc.code}")
            except Exception as exc:
                result = (False, f"local AI model service unavailable ({type(exc).__name__})")
            self._health_cache = result
            self._health_cache_at = now
            return result

    def complete(self, system: str, user: str) -> str:
        return self.complete_with_usage(system, user)[0]

    def complete_with_usage(
        self, system: str, user: str,
    ) -> tuple[str, dict[str, int] | None]:
        """Return the chat message and provider-reported token usage when present."""
        return self._request(system, user, {"type": "json_object"})

    def complete_structured_with_usage(
        self, system: str, user: str, name: str, schema: dict[str, Any],
    ) -> tuple[str, dict[str, int] | None]:
        if not self._structured_outputs:
            return self.complete_with_usage(system, user)
        return self._request(system, user, self._response_format(name, schema))

    def _response_format(self, name: str, schema: dict[str, Any]) -> dict[str, Any]:
        if not self._structured_outputs:
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": name, "strict": True, "schema": _strict_schema(schema),
            },
        }

    def request_token_reserve(
        self, system: str, user: str, name: str, schema: dict[str, Any],
    ) -> tuple[int, int]:
        body = self._body(system, user, self._response_format(name, schema))
        self._check_request_budget(body)
        return len(body), self._max_output_tokens

    def _body(self, system: str, user: str, response_format: dict[str, Any]) -> bytes:
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "response_format": response_format,
        }
        if self._openai:
            # Current OpenAI chat models use max_completion_tokens; GPT-6 Luna
            # supports a no-reasoning mode for this bounded structured scoring task.
            payload["max_completion_tokens"] = self._max_output_tokens
            if self._model == "gpt-6-luna":
                payload["reasoning_effort"] = "none"
        else:
            payload["max_tokens"] = self._max_output_tokens
        return json.dumps(payload).encode("utf-8")

    def _check_request_budget(self, body: bytes) -> None:
        # Serialized UTF-8 bytes conservatively bound input tokens, including both schemas
        # and chat wrappers; 64 extra tokens reserve service-side message framing.
        if len(body) + 64 + self._max_output_tokens > self._context_window_tokens:
            raise AIUnavailable(
                "AI_REQUEST_BUDGET_EXCEEDED: full request plus output reserve exceeds "
                "the configured context window")

    def _request(
        self, system: str, user: str, response_format: dict[str, Any],
    ) -> tuple[str, dict[str, int] | None]:
        body = self._body(system, user, response_format)
        self._check_request_budget(body)
        request = Request(
            self._endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self._api_key.reveal()}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise AIUnavailable(
                f"AI provider returned {provider_error(exc)}",
                retryable=exc.code == 408 or exc.code >= 500) from None
        except (URLError, TimeoutError, OSError):
            raise AIUnavailable("AI provider request failed", retryable=True) from None

        if len(raw) > _MAX_RESPONSE_BYTES:
            raise AIUnavailable("AI provider response exceeded the size limit")
        try:
            payload: Any = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AIUnavailable("AI provider returned invalid JSON") from None

        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise AIUnavailable("AI provider response has no chat message") from None
        if not isinstance(content, str) or not content.strip():
            raise AIUnavailable("AI provider returned an empty chat message")
        usage = payload.get("usage") if isinstance(payload, dict) else None
        reported = None
        if isinstance(usage, dict):
            reported = {
                key: value for key in ("prompt_tokens", "completion_tokens")
                if isinstance(value := usage.get(key), int)
                and not isinstance(value, bool) and value >= 0
            } or None
        return content, reported


def _strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Require every object field for OpenAI strict mode; nullable fields stay nullable."""
    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "default":
            continue
        if isinstance(value, dict):
            result[key] = _strict_schema(value)
        elif isinstance(value, list):
            result[key] = [
                _strict_schema(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            result[key] = value
    if result.get("type") == "object":
        result["required"] = list(result.get("properties", {}))
        result["additionalProperties"] = False
    return result
