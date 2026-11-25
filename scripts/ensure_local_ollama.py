"""Fail fast unless the configured Ollama model is available locally."""

from __future__ import annotations

import argparse
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()

    endpoint = args.base_url.rstrip("/") + "/models"
    request = Request(endpoint, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError):
        raise SystemExit(
            f"Local AI service is unavailable at {args.base_url}. Start Ollama before starting this paper worker."
        )

    rows = payload.get("data", []) if isinstance(payload, dict) else []
    available = {str(row.get("id", "")) for row in rows if isinstance(row, dict)}
    if args.model not in available:
        raise SystemExit(
            f"Required local model {args.model!r} is not available. Pull the configured model before starting this worker."
        )
    print(f"Local AI preflight passed: {args.model} is available.")


if __name__ == "__main__":
    main()
