"""Operator-run, GET-only Kite production connectivity probe."""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone

from stockmarket.core.data.kite_client import KiteConnectClient, parse_kite_timestamp
from stockmarket.core.data.kite_usage import KiteUsageController, KiteUsagePolicy
from stockmarket.core.persistence.database import SQLiteDatabase
from stockmarket.core.persistence.migrations import migrate
from stockmarket.core.persistence.repositories import Store


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True, help="One independently reviewed NSE cash symbol")
    parser.add_argument("--authorize-production-read", action="store_true", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9&-]{0,29}", args.symbol):
        parser.error("expected a canonical NSE cash symbol")
    env = dict(os.environ, KITE_ENVIRONMENT="production")
    db = SQLiteDatabase()
    try:
        migrate(db)
        client = KiteConnectClient.from_env(
            env, KiteUsageController(Store(db).kite_usage, KiteUsagePolicy.from_env(env)))
        checks = {}
        for endpoint, category in (
            ("/user/profile", "account"), ("/user/margins/equity", "account"),
            ("/portfolio/positions", "reconciliation"),
            ("/portfolio/holdings", "reconciliation"), ("/orders", "reconciliation"),
            ("/trades", "reconciliation"),
        ):
            response = client.api_request_json(
                method="GET", endpoint=endpoint, category=category, purpose="read-only deployment preflight")
            checks[endpoint] = isinstance(response, list if endpoint in {"/orders", "/trades", "/portfolio/holdings"} else dict)
        quote = client.api_request_json(
            method="GET", endpoint="/quote", category="quote",
            purpose="read-only deployment quote preflight", query={"i": f"NSE:{args.symbol}"})
        at = parse_kite_timestamp(quote[f"NSE:{args.symbol}"]["timestamp"])
        age = (datetime.now(timezone.utc) - at).total_seconds()
        checks["fresh_quote"] = 0 <= age <= 30
        print(json.dumps({"checks": checks, "quote_age_seconds": round(age, 2)}))
        return 0 if all(checks.values()) else 1
    except Exception as exc:
        print(f"Kite read-only preflight failed: {type(exc).__name__}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
