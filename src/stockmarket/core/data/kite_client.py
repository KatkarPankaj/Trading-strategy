"""Explicit allowlisted REST access to Kite Connect with guarded request accounting."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from collections import deque
from pathlib import Path
from threading import Lock
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from ..security import Secret, get_secret, require_https
from .kite_usage import KiteUsageController

_API_BASE = "https://api.kite.trade"
_LOGIN_BASE = "https://kite.zerodha.com/connect/login"
_SANDBOX_API_BASE = "https://sandbox.kite.trade"
_SANDBOX_LOGIN_BASE = "https://sandbox.kite.trade/connect/login"


def parse_kite_timestamp(value: datetime | str) -> datetime:
    """Interpret Kite's offset-free exchange timestamps as India local time."""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        return parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    return parsed
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def default_access_token_path() -> Path:
    """Use a per-user state directory instead of writing bearer tokens into the repo."""
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    else:
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return root / "TradingStrategy" / "kite_access_token.txt"


class KiteConnectError(RuntimeError):
    """A Kite operation failed without retaining provider response or credential text."""

    def __init__(self, code: str, *, status_code: int | None = None) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        del request, response, code, message, headers, new_url
        return None


class KiteConnectClient:
    """A dormant-by-default Kite client; it performs no requests during construction."""

    def __init__(
        self,
        api_key: str,
        usage: KiteUsageController,
        *,
        api_secret: Secret | None = None,
        access_token: Secret | None = None,
        access_token_file: Path | None = None,
        timeout_seconds: float = 10,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        environment: str = "production",
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip() or len(api_key) > 256 \
                or not api_key.isascii() or ":" in api_key \
                or any(char.isspace() or ord(char) < 33 for char in api_key):
            raise ValueError("KITE_API_KEY must be configured")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) \
                or not 1 <= timeout_seconds <= 60:
            raise ValueError("KITE_REQUEST_TIMEOUT_SECONDS must be in [1, 60]")
        access_token_file = access_token_file or default_access_token_path()
        if not isinstance(access_token_file, Path):
            raise TypeError("access_token_file must be a Path")
        if not access_token_file.name:
            raise ValueError("KITE_ACCESS_TOKEN_FILE must name a file")
        if api_secret is not None and not isinstance(api_secret, Secret):
            raise TypeError("api_secret must be a Secret")
        if not isinstance(environment, str) or environment not in {"production", "sandbox"}:
            raise ValueError("KITE_ENVIRONMENT must be production or sandbox")
        if access_token is not None and (
            not isinstance(access_token, Secret)
            or not access_token.reveal().isascii()
            or any(char.isspace() for char in access_token.reveal())
        ):
            raise ValueError("KITE_ACCESS_TOKEN must be a non-empty opaque token")
        self._api_key = api_key.strip()
        self._api_secret = api_secret
        self._access_token = access_token
        self._access_token_file = access_token_file
        self._clock = clock
        self._environment = environment
        self._token_expiry_file = access_token_file.with_name(
            access_token_file.name + ".metadata.json")
        self._access_token_expires_at: datetime | None = self._read_token_expiry()
        self._usage = usage
        self._timeout_seconds = timeout_seconds
        self._rate_lock = Lock()
        self._last_by_class: dict[str, float] = {}
        self._order_timestamps: deque[float] = deque()

    @property
    def environment(self) -> str:
        """Configured endpoint family; sandbox requests never inherit production routing."""
        return self._environment

    def request_budget_status(self) -> dict[str, object]:
        """Read locally tracked capacity without making a provider request."""
        return self._usage.snapshot()

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], usage: KiteUsageController, *, load_access_token: bool = True,
    ) -> "KiteConnectClient":
        api_key_secret = get_secret("KITE_API_KEY", env, required=False)
        api_key = api_key_secret.reveal() if api_key_secret is not None else ""
        secret = get_secret("KITE_API_SECRET", env, required=False)
        token_file = Path(env.get("KITE_ACCESS_TOKEN_FILE") or default_access_token_path())
        token_env = dict(env)
        if "KITE_ACCESS_TOKEN_FILE" not in env and token_file.is_file():
            token_env["KITE_ACCESS_TOKEN_FILE"] = str(token_file)
        token = get_secret("KITE_ACCESS_TOKEN", token_env, required=False) if load_access_token else None
        try:
            timeout = float(env.get("KITE_REQUEST_TIMEOUT_SECONDS", "10"))
        except ValueError:
            raise ValueError("KITE_REQUEST_TIMEOUT_SECONDS must be a number") from None
        return cls(
            api_key, usage, api_secret=secret, access_token=token,
            access_token_file=token_file, timeout_seconds=timeout,
            environment=env.get("KITE_ENVIRONMENT", "production").strip().lower())

    def login_url(self) -> str:
        """Return the browser-login URL; the caller must perform the interactive login."""
        login_base = _SANDBOX_LOGIN_BASE if self._environment == "sandbox" else _LOGIN_BASE
        return f"{login_base}?{urlencode({'api_key': self._api_key, 'v': '3'})}"

    def websocket_url(self, *, user_id: str = "") -> str:
        """Build an authenticated stream URL for the in-process client only.

        The returned value contains a bearer token. Never log, display, persist, or
        include it in an exception.
        """
        self._require_current_access_token()
        base = "wss://ws-sandbox.kite.trade" if self._environment == "sandbox" \
            else "wss://ws.kite.trade"
        params = {"api_key": self._api_key,
                  "access_token": self._access_token.reveal()}
        if self._environment == "sandbox":
            if not isinstance(user_id, str) or not user_id.strip():
                raise KiteConnectError("KITE_SANDBOX_STREAM_USER_ID_REQUIRED")
            params["user_id"] = user_id.strip()
        return f"{base}/?{urlencode(params)}"

    def exchange_request_token(self, request_token: str) -> None:
        """Exchange one interactive-login token and atomically save the access token."""
        if self._api_secret is None:
            raise KiteConnectError("KITE_API_SECRET_NOT_CONFIGURED")
        if not isinstance(request_token, str) or not request_token.strip() \
                or len(request_token) > 512 or any(char.isspace() for char in request_token):
            raise ValueError("request_token must be a non-empty opaque token")
        token_value = request_token.strip()
        checksum = hashlib.sha256(
            (self._api_key + token_value + self._api_secret.reveal()).encode("utf-8")
        ).hexdigest()
        body = urlencode({
            "api_key": self._api_key,
            "request_token": token_value,
            "checksum": checksum,
        }).encode("ascii")
        response = self._send(
            method="POST",
            endpoint="/session/token",
            category="authentication",
            purpose="exchange interactive Kite request token",
            body=body,
            essential=True,
        )
        try:
            payload = json.loads(response.decode("utf-8"))
            access_token = payload["data"]["access_token"]
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            raise KiteConnectError("KITE_AUTH_RESPONSE_INVALID") from None
        if payload.get("status") != "success" or not isinstance(access_token, str) \
                or not access_token.strip() or any(char.isspace() for char in access_token):
            raise KiteConnectError("KITE_AUTHENTICATION_FAILED")
        self._write_access_token(access_token.strip())
        self._access_token = Secret(access_token.strip())
        self._access_token_expires_at = self._next_token_expiry(self._now())
        self._write_token_expiry(self._access_token_expires_at)

    def download_instrument_master(self) -> bytes:
        """Download the full provider reference dump; this is one explicitly tracked REST call."""
        self._require_current_access_token()
        return self._send(
            method="GET",
            endpoint="/instruments",
            category="instrument_master",
            purpose="refresh cached Kite instrument reference data",
            body=None,
            essential=False,
        )

    def api_request_json(
        self, *, method: str, endpoint: str, category: str, purpose: str,
        query: Mapping[str, str | int] | None = None,
        form: Mapping[str, str | int | float] | None = None,
        essential: bool = False,
    ) -> object:
        """Call an explicitly allowlisted Kite v3 endpoint and parse its success envelope.

        Mutation requests are never retried here. The caller must reconcile an ambiguous
        submit against Kite's order book before considering any resubmission.
        """
        self._require_current_access_token()
        self._validate_api_endpoint(method, endpoint)
        if query is not None and any(
            not isinstance(k, str) or not k or isinstance(v, bool)
            or not isinstance(v, (str, int))
            for k, v in query.items()
        ):
            raise ValueError("Kite query parameters must be simple string/integer values")
        if form is not None and any(
            not isinstance(k, str) or not k or isinstance(v, bool)
            or not isinstance(v, (str, int, float))
            for k, v in form.items()
        ):
            raise ValueError("Kite form values must be scalar values")
        if category == "protection" and method == "POST" and (
                not form or form.get("transaction_type") != "SELL"
                or form.get("product") != "CNC" or form.get("exchange") != "NSE"):
            raise ValueError("the protection reserve only permits NSE CNC sell orders")
        encoded = urlencode(query or {}, doseq=True)
        body = urlencode(form or {}).encode("utf-8") if form is not None else None
        response = self._send(
            method=method, endpoint=endpoint, category=category, purpose=purpose,
            body=body, essential=essential, query_string=encoded,
        )
        try:
            payload = json.loads(response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise KiteConnectError("KITE_RESPONSE_INVALID_JSON") from None
        if not isinstance(payload, dict) or payload.get("status") != "success" \
                or "data" not in payload:
            # Do not retain provider messages; they may echo submitted values.
            raise KiteConnectError("KITE_PROVIDER_REQUEST_FAILED")
        return payload["data"]

    @staticmethod
    def _validate_api_endpoint(method: str, endpoint: str) -> None:
        if not isinstance(method, str) or not isinstance(endpoint, str):
            raise TypeError("method and endpoint must be strings")
        if method == "GET" and endpoint in {
            "/user/profile", "/user/margins/equity", "/portfolio/positions",
            "/portfolio/holdings",
            "/orders", "/trades", "/quote", "/quote/ohlc", "/quote/ltp",
        }:
            return
        if method == "POST" and endpoint == "/orders/regular":
            return
        if method in {"GET", "PUT", "DELETE"} and endpoint.startswith("/orders/"):
            order_id = endpoint.removeprefix("/orders/").removeprefix("regular/")
            if order_id.isdigit() and len(order_id) <= 24:
                return
        if method == "GET" and endpoint.startswith("/instruments/historical/"):
            parts = endpoint.removeprefix("/instruments/historical/").split("/")
            if len(parts) == 2 and all(parts) and parts[0].isdigit() \
                    and parts[1] in {"minute", "3minute", "5minute", "10minute",
                                     "15minute", "30minute", "60minute", "day"}:
                return
        raise ValueError("Kite method/endpoint is not allowlisted")

    def _send(
        self, *, method: str, endpoint: str, category: str, purpose: str,
        body: bytes | None, essential: bool, query_string: str = "",
    ) -> bytes:
        self._wait_for_rate_limit(method, endpoint)
        sandbox = self._environment == "sandbox"
        api_base = _SANDBOX_API_BASE if sandbox else _API_BASE
        routed_endpoint = self._sandbox_route(endpoint) if sandbox else endpoint
        allowed_host = "sandbox.kite.trade" if sandbox else "api.kite.trade"
        url = require_https(
            api_base + routed_endpoint + (f"?{query_string}" if query_string else ""),
            allowed_hosts=frozenset({allowed_host}))
        ticket = self._usage.begin_request(
            category=category, method=method, endpoint=endpoint,
            purpose=purpose, essential=essential)
        headers = {
            "X-Kite-Version": "3",
            "Accept": "text/csv" if endpoint == "/instruments" else "application/json",
        }
        if self._access_token is not None and endpoint != "/session/token":
            headers["Authorization"] = (
                f"token {self._api_key}:{self._access_token.reveal()}")
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(url, data=body, headers=headers, method=method)
        opener = build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=self._timeout_seconds) as response:
                status_code = response.getcode()
                content = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            self._usage.record_response(ticket, error.code)
            raise KiteConnectError(
                "KITE_HTTP_ERROR", status_code=error.code) from None
        except TimeoutError:
            self._usage.record_failure(ticket, "TIMEOUT")
            raise KiteConnectError("KITE_REQUEST_TIMEOUT") from None
        except URLError:
            self._usage.record_failure(ticket, "CONNECTION_ERROR")
            raise KiteConnectError("KITE_CONNECTION_FAILED") from None
        except OSError:
            self._usage.record_failure(ticket, "CONNECTION_ERROR")
            raise KiteConnectError("KITE_CONNECTION_FAILED") from None
        self._usage.record_response(ticket, status_code)
        if status_code != 200:
            raise KiteConnectError("KITE_UNEXPECTED_HTTP_STATUS", status_code=status_code)
        if len(content) > _MAX_RESPONSE_BYTES:
            raise KiteConnectError("KITE_RESPONSE_TOO_LARGE")
        return content

    @staticmethod
    def _sandbox_route(endpoint: str) -> str:
        """Sandbox's documented OMS prefix; auth and instrument dump stay unprefixed."""
        if endpoint in {"/session/token", "/instruments"}:
            return endpoint
        return f"/oms{endpoint}"

    def _wait_for_rate_limit(self, method: str, endpoint: str) -> None:
        """Serialize this client's requests under documented Kite request ceilings."""
        if endpoint in {"/quote", "/quote/ohlc", "/quote/ltp"}:
            key, interval = "quote", 1.0
        elif endpoint.startswith("/instruments/historical/"):
            key, interval = "historical", 1 / 3
        else:
            # Leave a margin for dispatch jitter at the ten-request-per-second ceiling.
            key, interval = "general", 0.11
        with self._rate_lock:
            now = time.monotonic()
            if method == "POST" and endpoint == "/orders/regular":
                while self._order_timestamps and now - self._order_timestamps[0] >= 60:
                    self._order_timestamps.popleft()
                if len(self._order_timestamps) >= 400:
                    delay = 60 - (now - self._order_timestamps[0])
                    if delay > 0:
                        time.sleep(delay)
                    now = time.monotonic()
                    while self._order_timestamps and now - self._order_timestamps[0] >= 60:
                        self._order_timestamps.popleft()
            previous = self._last_by_class.get(key)
            if previous is not None:
                delay = interval - (now - previous)
                if delay > 0:
                    time.sleep(delay)
            now = time.monotonic()
            self._last_by_class[key] = now
            if method == "POST" and endpoint == "/orders/regular":
                self._order_timestamps.append(now)

    def _write_access_token(self, value: str) -> None:
        path = self._access_token_file
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".kite-token-", dir=path.parent)
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as token_file:
                token_file.write(value)
                token_file.write("\n")
                token_file.flush()
                os.fsync(token_file.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

    def _require_current_access_token(self) -> None:
        if self._access_token is None:
            raise KiteConnectError("KITE_ACCESS_TOKEN_NOT_CONFIGURED")
        if self._access_token_expires_at is None:
            raise KiteConnectError("KITE_ACCESS_TOKEN_EXPIRY_UNVERIFIED")
        if self._now() >= self._access_token_expires_at:
            self._access_token = None
            raise KiteConnectError("KITE_ACCESS_TOKEN_EXPIRED")

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Kite client clock must return an aware datetime")
        return value.astimezone(ZoneInfo("Asia/Kolkata"))

    @staticmethod
    def _next_token_expiry(now: datetime) -> datetime:
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Kite token issuance time must be timezone-aware")
        now = now.astimezone(ZoneInfo("Asia/Kolkata"))
        expiry = now.replace(hour=6, minute=0, second=0, microsecond=0)
        if now >= expiry:
            expiry += timedelta(days=1)
        return expiry.astimezone(timezone.utc)

    def _read_token_expiry(self) -> datetime | None:
        try:
            data = json.loads(self._token_expiry_file.read_text(encoding="utf-8"))
            value = datetime.fromisoformat(data["expires_at"])
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None
        token_fingerprint = hashlib.sha256(
            self._access_token.reveal().encode("utf-8")).hexdigest() \
            if self._access_token is not None else None
        if value.tzinfo is None or value.utcoffset() is None \
                or not token_fingerprint or data.get("token_sha256") != token_fingerprint:
            return None
        return value.astimezone(timezone.utc)

    def _write_token_expiry(self, expires_at: datetime) -> None:
        path = self._token_expiry_file
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".kite-token-meta-", dir=path.parent)
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as metadata:
                token_fingerprint = hashlib.sha256(
                    self._access_token.reveal().encode("utf-8")).hexdigest()
                json.dump({"expires_at": expires_at.astimezone(timezone.utc).isoformat(),
                           "token_sha256": token_fingerprint}, metadata)
                metadata.write("\n")
                metadata.flush()
                os.fsync(metadata.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

    def __repr__(self) -> str:
        return "KiteConnectClient(***)"
