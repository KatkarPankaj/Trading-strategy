"""Sanitized classification of provider HTTP errors."""

import json
from urllib.error import HTTPError


_BILLING_CODES = {
    "insufficient_quota",
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
}


def provider_error(exc: HTTPError) -> str:
    """Return allowlisted diagnostics without logging raw provider text."""
    message = f"HTTP {exc.code}"
    if exc.code != 429:
        return message
    try:
        body = json.loads(exc.read(32_768))
        error = body.get("error") if isinstance(body, dict) else None
    except (ValueError, OSError):
        error = None
    finally:
        exc.close()
    if isinstance(error, dict):
        for field in ("code", "type"):
            value = error.get(field)
            if isinstance(value, str) and value in _BILLING_CODES:
                return f"{message} ({value})"
    return f"{message} (rate limit or unclassified quota)"
