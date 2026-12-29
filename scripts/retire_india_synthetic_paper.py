"""Retire the paused India synthetic evaluation worker after normal paper exits."""

import argparse

from scripts.india_paper_worker_profiles import (
    current, database, listener, online, powershell, read_profile, request,
)
from contextlib import closing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-pid", required=True, type=int)
    args = parser.parse_args()
    port = 8004
    if not online(port):
        return
    profile = read_profile(port)
    health = request(profile, "/health")
    provider = health.get("checks", {}).get("market_data_provider", {})
    loop = request(profile, "/paper/loop")
    if (
        health.get("trading_mode") != "PAPER"
        or not provider.get("detail", "").startswith("mock ")
        or loop.get("operator_entries_enabled") is not False
    ):
        raise RuntimeError("Expected a paused synthetic paper worker")
    state = current(profile, require_closed=True)
    if any(state[key] != 0 for key in (
        "positions", "reservations", "open_orders", "persisted_open_orders"
    )):
        raise RuntimeError("Synthetic ledger still has exposure or unresolved execution")
    with closing(database(profile["database_path"])) as ledger:
        if ledger.execute("SELECT 1 FROM autonomous_paper_cycle_locks LIMIT 1").fetchone():
            raise RuntimeError("Synthetic execution cycle is still in progress")
    if listener(port) != args.expected_pid:
        raise RuntimeError("Synthetic worker listener changed")
    powershell(f"Stop-Process -Id {args.expected_pid} -ErrorAction Stop")
    print(f"Retired flat synthetic paper worker on {port}")


if __name__ == "__main__":
    main()
