"""Fetch fresh Twelve Data quota evidence and configure the shared local budget."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from time import sleep
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def _fail(message: str) -> None:
    raise SystemExit(message)


def _get_usage(api_key: str) -> dict[str, object]:
    url = "https://api.twelvedata.com/api_usage?" + urlencode({"apikey": api_key})
    request = Request(url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError):
        _fail("Twelve Data usage check failed; credential and provider details were withheld.")
    if not isinstance(payload, dict) or payload.get("status") == "error":
        _fail("Twelve Data rejected the usage check; paper API was not started.")
    return payload


def _local_daily_credits(ledger: Path, day: str) -> int:
    if not ledger.exists():
        return 0
    try:
        uri = ledger.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            row = db.execute(
                "SELECT credits FROM credit_days WHERE day = ?", (day,),
            ).fetchone()
    except sqlite3.Error:
        _fail("Could not read the shared Twelve Data quota ledger; paper API was not started.")
    return int(row[0]) if row else 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--market", choices=("US", "IN"), default="US")
    parser.add_argument("--quote-report", type=Path, help="Record a read-only SPY freshness check")
    parser.add_argument(
        "--emit-env", action="store_true",
        help="print validated TWELVEDATA_* key/value lines for the parent launcher",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    key_name = os.environ.get("TWELVEDATA_API_KEY_FILE", "")
    key_path = Path(key_name)
    if not key_path.is_absolute():
        key_path = root / key_path
    if not key_name or not key_path.is_file():
        _fail("Twelve Data key file is missing; paper API was not started.")
    try:
        api_key = key_path.read_text(encoding="utf-8").strip()
    except OSError:
        _fail("Twelve Data key file could not be read; paper API was not started.")
    if not api_key:
        _fail("Twelve Data key file is empty; paper API was not started.")

    usage = _get_usage(api_key)
    if args.quote_report:
        quotes = []
        if int(usage.get("plan_limit") or 0) > int(usage.get("current_usage") or 0):
            request = Request("https://api.twelvedata.com/quote?symbol=SPY",
                              headers={"Authorization": "apikey " + api_key})
            for attempt in range(2):
                if attempt:
                    sleep(65)
                try:
                    with urlopen(request, timeout=15) as response:
                        quote = json.load(response)
                    row = {key: quote.get(key) for key in ("timestamp", "datetime", "is_market_open", "code")}
                    if str(row["timestamp"]).isdigit():
                        row["age_seconds"] = round(datetime.now(timezone.utc).timestamp() - int(row["timestamp"]), 2)
                    quotes.append(row)
                except (OSError, ValueError):
                    quotes.append({"status": "UNAVAILABLE"})
                    break
        data = {
            "checked_at": datetime.now(timezone.utc).isoformat(), "symbol": "SPY",
            "usage": {key: usage.get(key) for key in ("plan_limit", "plan_daily_limit", "current_usage", "daily_usage")},
            "quotes": quotes,
            "advancing": len(quotes) == 2 and all(str(row.get("timestamp")).isdigit() for row in quotes)
            and int(quotes[1]["timestamp"]) > int(quotes[0]["timestamp"]),
            "worker_feed_changed": False,
        }
        args.quote_report.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return
    try:
        minute_limit = int(usage["plan_limit"])
        daily_limit = int(usage["plan_daily_limit"])
        provider_daily_used = int(usage["daily_usage"])
        observed = datetime.fromisoformat(str(usage["timestamp"]).replace("Z", "+00:00"))
        # Twelve Data's /api_usage currently returns a naive UTC timestamp.
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError):
        _fail("Twelve Data did not return the quota fields required by this profile.")

    now = datetime.now(timezone.utc)
    if minute_limit < 2 or daily_limit <= 679 or provider_daily_used < 0:
        _fail("Twelve Data plan cannot support the configured US and India paper allocations.")
    if abs((now - observed.astimezone(timezone.utc)).total_seconds()) > 120:
        _fail("Twelve Data quota evidence is stale; paper API was not started.")

    ledger = root / "outputs" / "twelvedata_us_credits.db"
    local_used = _local_daily_credits(ledger, observed.astimezone(timezone.utc).date().isoformat())
    baseline = max(0, provider_daily_used - local_used)
    india_daily = daily_limit - 679
    stamp = observed.astimezone(timezone.utc).isoformat(timespec="seconds")

    configured = {
        "TWELVEDATA_API_KEY_FILE_US": str(key_path),
        "TWELVEDATA_API_KEY_FILE_IN": str(key_path),
        "TWELVEDATA_REQUESTS_PER_MINUTE": str(minute_limit),
        "TWELVEDATA_REQUESTS_PER_MINUTE_US": str(minute_limit - 1),
        "TWELVEDATA_REQUESTS_PER_MINUTE_IN": "1",
        "TWELVEDATA_DAILY_CREDITS_US": str(daily_limit),
        "TWELVEDATA_DAILY_CREDITS_IN": str(india_daily),
        "TWELVEDATA_US_ALLOCATION_CONFIRMED": "true",
        "TWELVEDATA_DAILY_USED_BASELINE_US": str(baseline),
        "TWELVEDATA_QUOTA_EVIDENCE_AT_US": stamp,
        "TWELVEDATA_QUOTA_EVIDENCE_SOURCE_US": "Twelve Data /api_usage plus shared local ledger",
        "TWELVEDATA_CREDIT_LEDGER_US": "outputs/twelvedata_us_credits.db",
        "TWELVEDATA_CREDIT_LEDGER_IN": "outputs/twelvedata_us_credits.db",
    }
    os.environ.update(configured)
    if args.emit_env:
        for name, value in configured.items():
            print(f"{name}={value}")
        return
    print(
        f"Preparing {args.market} with Twelve Data {usage.get('plan_category', 'reported')} quota: "
        f"{minute_limit}/min, {daily_limit}/day; US forecast 679/day; "
        f"India cap {india_daily}/day including the {baseline}-credit shared baseline."
    )


if __name__ == "__main__":
    main()
