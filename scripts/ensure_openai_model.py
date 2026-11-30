"""Verify OpenAI API credentials and configured model without generating tokens."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-file", required=True)
    args = parser.parse_args()

    parsed = urlparse(args.base_url)
    if parsed.scheme != "https" or parsed.hostname != "api.openai.com" \
            or parsed.path.rstrip("/") != "/v1" or parsed.query or parsed.fragment:
        raise SystemExit("OpenAI preflight requires https://api.openai.com/v1.")
    try:
        key = Path(args.api_key_file).read_text(encoding="utf-8").strip()
    except OSError:
        raise SystemExit("Configured OpenAI API key file is unavailable.") from None
    if not key:
        raise SystemExit("Configured OpenAI API key file is empty.")

    request = Request(
        args.base_url.rstrip("/") + "/models",
        headers={"Accept": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.loads(response.read(1_048_577).decode("utf-8"))
    except HTTPError as exc:
        raise SystemExit(f"OpenAI preflight failed with HTTP {exc.code}; key was not displayed.") from None
    except (URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError):
        raise SystemExit("OpenAI preflight could not verify the configured endpoint/model.") from None

    rows = payload.get("data", []) if isinstance(payload, dict) else []
    available = {str(row.get("id", "")) for row in rows if isinstance(row, dict)}
    if args.model not in available:
        raise SystemExit(f"Configured OpenAI model {args.model!r} is not available to this key.")
    print(f"OpenAI preflight passed: {args.model} is available; no completion tokens were used.")


if __name__ == "__main__":
    main()
