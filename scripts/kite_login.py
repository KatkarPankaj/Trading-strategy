"""Operator-driven, once-per-trading-day Kite authentication (never auto-runs)."""

from __future__ import annotations

import argparse
import getpass
import os
import webbrowser
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from stockmarket.core.data.kite_client import KiteConnectClient, KiteConnectError, default_access_token_path
from stockmarket.core.data.kite_usage import KiteUsageController, KiteUsageError, KiteUsagePolicy
from stockmarket.core.persistence.database import SQLiteDatabase
from stockmarket.core.persistence.migrations import migrate
from stockmarket.core.persistence.repositories import Store
from stockmarket.core.security import SecretMissingError, get_secret


class LoginInputError(ValueError):
    """A fixed, credential-free login diagnostic."""


def load_login_environment(path: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    if path is None:
        return env
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise LoginInputError("The private environment file contains an invalid setting line.")
        env[name] = value
    for name in ("KITE_API_KEY", "KITE_API_SECRET", "KITE_ACCESS_TOKEN"):
        if env.get(name) and env.get(f"{name}_FILE"):
            raise LoginInputError(f"{name} conflicts with its file-backed setting. Use a clean shell.")
    return env


def extract_request_token(value: str, redirect_url: str | None = None) -> str:
    value = value.strip()
    if not value:
        raise LoginInputError("Token entry was cancelled or blank. Start a fresh Kite sign-in.")
    if "://" in value:
        try:
            redirect = urlsplit(value)
            if redirect.scheme not in {"http", "https"} or not redirect.hostname or redirect.username:
                raise ValueError
            if redirect_url:
                expected = urlsplit(redirect_url)
                if (redirect.scheme, redirect.hostname, redirect.port, redirect.path or "/") != (
                    expected.scheme, expected.hostname, expected.port, expected.path or "/"
                ):
                    raise LoginInputError("The pasted URL does not match the configured Kite redirect.")
            parameters = parse_qs(redirect.query, keep_blank_values=True, max_num_fields=40)
        except LoginInputError:
            raise
        except ValueError:
            raise LoginInputError("The pasted Kite redirect URL is invalid.") from None
        if "status" in parameters and parameters["status"] != ["success"]:
            raise LoginInputError("The Kite redirect did not report a successful sign-in.")
        tokens = parameters.get("request_token", [])
        if len(tokens) != 1:
            raise LoginInputError("The redirect must contain exactly one request_token value.")
        value = tokens[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", value):
        raise LoginInputError("Enter a fresh request_token or the full redirect URL.")
    return value


def diagnostic(exc: BaseException, stage: str) -> str:
    if isinstance(exc, LoginInputError):
        return str(exc)
    if isinstance(exc, SecretMissingError):
        return "A configured credential file is missing or empty. Check the private Kite environment."
    if isinstance(exc, KiteConnectError):
        status = exc.status_code
        if status in {400, 401, 403}:
            return (f"Kite rejected the token exchange (HTTP {status}). Sign in again and use the fresh "
                    "one-time token. If it still fails, verify the API key and secret belong to the same app.")
        if status == 429:
            return "Kite rate-limited the token exchange (HTTP 429). Wait before signing in again."
        if status:
            return f"Kite returned HTTP {status} during {stage}."
        return "Kite did not return a usable session. Check connectivity and start a fresh sign-in."
    if isinstance(exc, KiteUsageError):
        return "The local Kite request budget or usage tracker blocked the exchange."
    if isinstance(exc, (EOFError, KeyboardInterrupt)):
        return "Token entry cancelled. Start a fresh Kite sign-in."
    if isinstance(exc, ValueError):
        return f"Invalid local settings or input during {stage}. Check the private Kite configuration."
    return f"{stage} failed ({type(exc).__name__})."


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Complete the interactive Kite login and store today's token locally.")
    parser.add_argument("--environment", choices=("production", "sandbox"), default=None,
                        help="must match KITE_ENVIRONMENT when explicitly configured")
    parser.add_argument("--env-file", type=Path, help="load the existing private India environment for this process")
    parser.add_argument("--no-browser", action="store_true",
                        help="accept a redirect from an already-open Kite login without opening a browser")
    args = parser.parse_args()

    stage = "environment loading"
    try:
        env = load_login_environment(args.env_file)
        configured = env.get("KITE_ENVIRONMENT", "").strip().lower()
        if args.environment and configured and args.environment != configured:
            raise LoginInputError("The requested environment conflicts with KITE_ENVIRONMENT.")
        environment = args.environment or configured or "production"
        if environment not in {"production", "sandbox"}:
            raise LoginInputError("KITE_ENVIRONMENT must be production or sandbox.")
        env["KITE_ENVIRONMENT"] = environment
        stage = "credential validation"
        for name in ("KITE_API_KEY", "KITE_API_SECRET"):
            if not get_secret(name, env, required=False):
                raise LoginInputError(f"{name} is missing or empty. Load the private Kite environment.")
        # A fresh exchange does not require the previous access token, even if it is malformed.
        token_path = Path(env.pop("KITE_ACCESS_TOKEN_FILE", "") or default_access_token_path())
        env["KITE_ACCESS_TOKEN_FILE"] = str(token_path)
        env.pop("KITE_ACCESS_TOKEN", None)
        stage = "usage database setup"
        usage_path = Path(env.get("KITE_LOGIN_USAGE_DATABASE") or
                          token_path.with_name("kite_login_usage.db"))
        usage_path.parent.mkdir(parents=True, exist_ok=True)
        db = SQLiteDatabase(str(usage_path))
        try:
            migrate(db)
            store = Store(db)
            usage = KiteUsageController(store.kite_usage, KiteUsagePolicy.from_env(env))
            stage = "client configuration"
            client = KiteConnectClient.from_env(env, usage, load_access_token=False)
            login_url = client.login_url()
            stage = "browser launch"
            print(f"Opening Kite {environment} sign-in. Do not share the browser URL.")
            if not args.no_browser and not webbrowser.open(login_url):
                raise LoginInputError("Could not open the Kite sign-in page. Check the default browser.")
            print("Paste the registered redirect URL or its request_token into the local hidden prompt.")
            stage = "request token validation"
            request_token = extract_request_token(
                getpass.getpass("Kite redirect URL or request token (input hidden): "), env.get("KITE_REDIRECT_URL"))
            stage = "token exchange"
            client.exchange_request_token(request_token)
        finally:
            db.close()
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Kite sign-in failed: {diagnostic(exc, stage)}")
        return 1
    print(f"Kite {environment} access token saved to the user state path; token value hidden.")
    print("The token expires at 06:00 IST on the next day. Run this command again after expiry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
