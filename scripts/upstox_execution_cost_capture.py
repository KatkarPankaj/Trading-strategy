"""Capture private, timestamped book observations from the running local paper API."""

import argparse
from datetime import datetime
import json
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from scripts.run_india_upstox_paper import ROOT, environment
from stockmarket.core.data.upstox import DataUnavailable, UpstoxProvider


def capture_depth(provider, instruments, output, now):
    for instrument_id, row in provider.rest_quotes(instruments).items():
        depth = row.get("depth") or {}
        bids, asks = depth.get("buy", []), depth.get("sell", [])
        if not bids or not asks or not 0 < bids[0]["price"] <= asks[0]["price"]:
            continue
        output.write(json.dumps({
            "captured_at": now.isoformat(), "provider": "upstox_rest_full_quote",
            "instrument_id": instrument_id, "timestamp": row.get("timestamp"),
            "last_trade_time": row.get("last_trade_time"),
            "last_price": row.get("last_price"), "bids": bids[:5], "asks": asks[:5],
        }) + "\n")
    output.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--with-depth", action="store_true")
    args = parser.parse_args()
    if not 5 <= args.seconds <= 22500:
        parser.error("Capture duration must be between 5 seconds and one NSE session")
    env = environment()
    token = (ROOT / Path(env["API_TOKEN_FILE"])).read_text(encoding="utf-8-sig").strip()
    provider = None
    instruments = {}
    if args.with_depth:
        rows = json.loads(Path(env["INSTRUMENT_MASTER_FILE"]).read_text(encoding="utf-8"))
        instruments = {f"XNSE:{row['symbol']}": SimpleNamespace(instrument_id=f"XNSE:{row['symbol']}", **row)
                       for row in rows}
        upstox_token = Path(env["UPSTOX_ANALYTICS_TOKEN_FILE"]).read_text(encoding="utf-8-sig").strip()
        provider = UpstoxProvider(instruments, upstox_token, markets=None)
    endpoint = "http://127.0.0.1:8006/market-data/upstox/status"
    folder = ROOT / "outputs/india-upstox-paper/execution-cost-evidence"
    folder.mkdir(parents=True, exist_ok=True)
    ist = ZoneInfo("Asia/Kolkata")
    start = datetime.now(ist)
    end = monotonic() + args.seconds
    seen, errors = {}, 0
    count = 0
    depth_calls = depth_errors = 0
    next_depth = monotonic()
    with (folder / f"book-{start:%Y%m%d-%H%M%S-%f}.jsonl").open("x", encoding="utf-8") as output:
        while monotonic() < end:
            try:
                with urlopen(Request(endpoint, headers={"Authorization": f"Bearer {token}"}), timeout=3) as response:
                    feed = json.load(response)
            except (URLError, ValueError):
                errors += 1
                sleep(5)
                continue
            now = datetime.now(ist)
            if provider is not None and feed.get("connected") and monotonic() >= next_depth:
                next_depth = monotonic() + 30
                depth_calls += 1
                try:
                    capture_depth(provider, instruments.values(), output, now)
                except DataUnavailable as exc:
                    depth_errors += 1
                    if "HTTP 429" in str(exc):
                        provider = None
            if feed.get("provider") == "upstox" and feed.get("connected"):
                for q in feed["quotes"]:
                    age, bid, ask = q["age_seconds"], q["bid"], q["ask"]
                    if age is None or not 0 <= age <= 60 or not bid or not ask or not 0 < bid <= ask:
                        continue
                    key = q["timestamp"], bid, ask
                    if seen.get(q["instrument_id"]) == key:
                        continue
                    seen[q["instrument_id"]] = key
                    output.write(json.dumps({"captured_at": now.isoformat(), "provider": "upstox",
                                             **q, "spread_bps": (ask - bid) / ((ask + bid) / 2) * 1e4}) + "\n")
                    count += 1
                output.flush()
            sleep(min(5, max(0, end - monotonic())))
    print(json.dumps({"observations": count, "symbols": len(seen), "read_errors": errors,
                      "depth_calls": depth_calls, "depth_errors": depth_errors}))


if __name__ == "__main__":
    main()
