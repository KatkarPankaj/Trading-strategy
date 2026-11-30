"""Operator-driven, once-per-trading-day Kite authentication (never auto-runs)."""

from __future__ import annotations

import argparse
import getpass
import os
import webbrowser
from pathlib import Path

from stockmarket.core.data.kite_client import KiteConnectClient, default_access_token_path
from stockmarket.core.data.kite_usage import KiteUsageController, KiteUsagePolicy
from stockmarket.core.persistence.database import SQLiteDatabase
from stockmarket.core.persistence.migrations import migrate
from stockmarket.core.persistence.repositories import Store


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Complete the interactive Kite login and store today's token locally.")
    parser.add_argument("--environment", choices=("production", "sandbox"), default=None,
                        help="must match KITE_ENVIRONMENT; prompts if omitted")
    parser.add_argument("--no-browser", action="store_true",
                        help="print the login URL instead of opening a browser")
    args = parser.parse_args()

    env = dict(os.environ)
    if args.environment:
        env["KITE_ENVIRONMENT"] = args.environment
    environment = env.get("KITE_ENVIRONMENT", "production").strip().lower()
    if environment not in {"production", "sandbox"}:
        parser.error("KITE_ENVIRONMENT must be production or sandbox")
    try:
        token_path = Path(env.get("KITE_ACCESS_TOKEN_FILE") or default_access_token_path())
        usage_path = Path(env.get("KITE_LOGIN_USAGE_DATABASE") or
                          token_path.with_name("kite_login_usage.db"))
        usage_path.parent.mkdir(parents=True, exist_ok=True)
        db = SQLiteDatabase(str(usage_path))
        try:
            migrate(db)
            store = Store(db)
            usage = KiteUsageController(store.kite_usage, KiteUsagePolicy.from_env(env))
            client = KiteConnectClient.from_env(env, usage)
            login_url = client.login_url()
            print(f"Opening Kite {environment} sign-in. Do not share the browser URL.")
            if args.no_browser or not webbrowser.open(login_url):
                print(login_url)
            print("After successful sign-in, copy request_token from the registered redirect URL.")
            request_token = getpass.getpass("Kite request token (input hidden): ")
            client.exchange_request_token(request_token)
        finally:
            db.close()
    except Exception as exc:
        # Exception messages from adapters are allowlisted codes; never display values.
        # Do not echo exception messages: HTTP/library errors may include a URL,
        # request body, API key or one-time credential.
        print(f"Kite sign-in failed: {type(exc).__name__}")
        return 1
    print(f"Kite {environment} access token saved to the user state path; token value hidden.")
    print("The token expires at 06:00 IST on the next day. Run this command again after expiry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
