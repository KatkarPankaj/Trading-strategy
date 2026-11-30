from __future__ import annotations

from datetime import datetime, timezone

import pytest

from stockmarket.core.data.kite_client import KiteConnectClient, KiteConnectError
from stockmarket.core.security import Secret


def test_daily_token_expiry_is_next_six_am_india():
    before_six = datetime.fromisoformat("2026-11-27T00:15:00+00:00")  # 05:45 IST
    after_six = datetime.fromisoformat("2026-11-27T00:30:00+00:00")  # 06:00 IST
    before_expiry = KiteConnectClient._next_token_expiry(before_six)
    after_expiry = KiteConnectClient._next_token_expiry(after_six)
    assert before_expiry == datetime.fromisoformat("2026-11-27T00:30:00+00:00")
    assert after_expiry == datetime.fromisoformat("2026-11-28T00:30:00+00:00")


def test_missing_expiry_metadata_requires_fresh_authentication(tmp_path):
    now = datetime.fromisoformat("2026-11-27T01:00:00+00:00")
    client = KiteConnectClient("test-key", object(), access_token=Secret("opaque-token"),
                               access_token_file=tmp_path / "token.txt", clock=lambda: now)
    with pytest.raises(KiteConnectError, match="EXPIRY_UNVERIFIED"):
        client._require_current_access_token()


def test_expired_token_is_rejected_before_any_request(tmp_path):
    now = datetime.fromisoformat("2026-11-27T01:00:00+00:00")
    client = KiteConnectClient("test-key", object(), access_token=Secret("opaque-token"),
                               access_token_file=tmp_path / "token.txt", clock=lambda: now)
    client._access_token_expires_at = datetime.fromisoformat("2026-11-27T00:30:00+00:00")
    with pytest.raises(KiteConnectError, match="EXPIRED"):
        client._require_current_access_token()


def test_expiry_metadata_is_bound_to_the_token_value(tmp_path):
    now = datetime.fromisoformat("2026-11-27T01:00:00+00:00")
    token_path = tmp_path / "token.txt"
    client = KiteConnectClient("test-key", object(), access_token=Secret("token-one"),
                               access_token_file=token_path, clock=lambda: now)
    client._write_token_expiry(datetime.fromisoformat("2026-11-28T00:30:00+00:00"))
    matching = KiteConnectClient("test-key", object(), access_token=Secret("token-one"),
                                 access_token_file=token_path, clock=lambda: now)
    changed = KiteConnectClient("test-key", object(), access_token=Secret("token-two"),
                                access_token_file=token_path, clock=lambda: now)
    matching._require_current_access_token()
    with pytest.raises(KiteConnectError, match="EXPIRY_UNVERIFIED"):
        changed._require_current_access_token()


def test_sandbox_uses_fixed_host_login_and_documented_route_mapping(tmp_path):
    client = KiteConnectClient("sandboxdemo", object(), environment="sandbox",
                               access_token_file=tmp_path / "sandbox-token.txt")
    assert client.login_url().startswith("https://sandbox.kite.trade/connect/login?")
    assert client._sandbox_route("/portfolio/holdings") == "/oms/portfolio/holdings"
    assert client._sandbox_route("/orders/regular") == "/oms/orders/regular"
    assert client._sandbox_route("/session/token") == "/session/token"
    assert client._sandbox_route("/instruments") == "/instruments"
    with pytest.raises(ValueError, match="KITE_ENVIRONMENT"):
        KiteConnectClient("key", object(), environment="other",
                          access_token_file=tmp_path / "invalid-token.txt")
