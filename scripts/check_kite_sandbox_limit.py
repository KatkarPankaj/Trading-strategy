"""Operator-run single sandbox LIMIT-order acceptance check."""

from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from stockmarket.core.data.kite_client import KiteConnectClient
from stockmarket.core.data.kite_instruments import KiteInstrumentMasterCache
from stockmarket.core.data.kite_usage import KiteUsageController, KiteUsagePolicy
from stockmarket.core.persistence.database import SQLiteDatabase
from stockmarket.core.persistence.migrations import migrate
from stockmarket.core.persistence.repositories import Store
from stockmarket.core.security import get_secret


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--limit-price", required=True)
    parser.add_argument("--authorize-sandbox-order", action="store_true", required=True)
    args = parser.parse_args()
    env = dict(os.environ)
    if env.get("KITE_ENVIRONMENT") != "sandbox" or env.get("KITE_SANDBOX_TESTING_ENABLED") != "true":
        parser.error("explicit sandbox environment and sandbox testing opt-in are required")
    if any(env.get(name, "false").lower() != "false"
           for name in ("LIVE_TRADING_ENABLED", "LIVE_AUTO_ENABLED")):
        parser.error("both live trading flags must be false")

    db = SQLiteDatabase()
    tag = "demo" + uuid4().hex[:16]
    try:
        key = get_secret("KITE_API_KEY", env, required=True)
        if key.reveal() != "sandboxdemo":
            raise ValueError("the shared sandbox key is required")
        source = Path(env["INDIA_KITE_INSTRUMENT_MASTER_FILE"]).read_bytes()
        if hashlib.sha256(source).hexdigest() != env["INDIA_KITE_INSTRUMENT_MASTER_SHA256"].lower():
            raise ValueError("reviewed instrument checksum mismatch")
        record = KiteInstrumentMasterCache.find(
            KiteInstrumentMasterCache._parse(source), "NSE", args.symbol)
        price = Decimal(args.limit_price)
        tick = Decimal(str(record.tick_size))
        if record.instrument_type != "EQ" or record.lot_size != 1 or not price.is_finite() \
                or not 0 < price <= 5000 or price % tick:
            raise ValueError("expected one NSE cash share at a valid tick within the pilot cap")
        migrate(db)
        client = KiteConnectClient.from_env(env, KiteUsageController(
            Store(db).kite_usage, KiteUsagePolicy.from_env(env)))
        payload = client.api_request_json(
            method="POST", endpoint="/orders/regular", category="orders",
            purpose="submit separately authorized sandbox LIMIT fixture",
            form={"exchange": "NSE", "tradingsymbol": record.trading_symbol,
                  "transaction_type": "BUY", "quantity": 1, "product": "CNC",
                  "order_type": "LIMIT", "validity": "DAY", "price": float(price), "tag": tag})
        order_id = str(payload["order_id"])
        if not order_id.isdigit():
            raise ValueError("sandbox did not return a numeric order ID")
        print(json.dumps({"sandbox_order_id": order_id, "tag": tag}))
        history = client.api_request_json(
            method="GET", endpoint=f"/orders/{order_id}", category="orders",
            purpose="inspect sandbox fixture order")
        state = str(history[-1]["status"]).upper()
        if state == "OPEN":
            client.api_request_json(
                method="DELETE", endpoint=f"/orders/regular/{order_id}", category="orders",
                purpose="cancel open sandbox fixture remainder")
            history = client.api_request_json(
                method="GET", endpoint=f"/orders/{order_id}", category="orders",
                purpose="confirm sandbox fixture cancellation")
            state = str(history[-1]["status"]).upper()
        trades = client.api_request_json(
            method="GET", endpoint="/trades", category="reconciliation",
            purpose="inspect sandbox fixture fills")
        filled = sum(int(row["quantity"]) for row in trades if str(row["order_id"]) == order_id)
        print(json.dumps({"status": state, "fixture_filled_quantity": filled}))
        return 0 if state in {"CANCELLED", "COMPLETE"} else 1
    except Exception as exc:
        print(f"Sandbox check incomplete: {type(exc).__name__}. Reconcile demo tag {tag} before a retry.")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
