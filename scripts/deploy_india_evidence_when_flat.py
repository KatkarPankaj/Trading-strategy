"""Wait for normal paper exits and deploy only the India evaluation worker."""

import argparse
import json
from datetime import datetime, time, timedelta
from subprocess import CalledProcessError
from time import monotonic, sleep

from scripts.india_paper_worker_profiles import (
    ARTIFACTS, IST, ROOT, assert_original_listener, current, database, listener,
    online, powershell, read_profile, request, start, validate_clone,
)
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.models import AssetClass, Instrument


def reconstructed_excursions(profile, outcome):
    instrument_id = outcome["instrument_id"]
    with database(profile["database_path"]) as db:
        symbol, exchange, market, asset, currency, zone, tick, lot = db.execute(
            "SELECT symbol, exchange, market, asset_class, currency, timezone, tick_size, lot_size "
            "FROM instruments WHERE instrument_id=?", (instrument_id,)).fetchone()
    instrument = Instrument(instrument_id, symbol, exchange, market, AssetClass(asset),
                            currency, zone, tick, lot)
    mark_at = datetime.fromisoformat(outcome["opened_at"])
    closed = datetime.fromisoformat(outcome["closed_at"])
    feed = MockProvider({instrument_id: instrument}, clock=lambda: mark_at, synthetic_india=True)
    entry = outcome["entry_price"]
    sign = 1 if outcome["side"] == "LONG" else -1
    moves = [0.0, sign * (outcome["exit_price"] - entry)]
    while mark_at <= closed:
        moves.append(sign * (feed.get_quote(instrument).price - entry))
        mark_at = mark_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return {"source": "RECONSTRUCTED_SYNTHETIC_MINUTE_MARKS_AND_EXIT_FILL",
            "gross_mfe_inr": round(max(moves) * outcome["entry_quantity"], 2),
            "gross_mae_inr": round(-min(moves) * outcome["entry_quantity"], 2)}


def write_report(path, report):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    now = datetime.now(IST)
    if now.date().isoformat() != args.session or now.time() >= time(15, 45):
        parser.error("session must match today's IST date before 15:45")
    profile = read_profile(8004)
    pid = assert_original_listener(profile)
    validate_clone(profile)
    tracked = {row["instrument_id"]: row["opened_at"]
               for row in request(profile, "/positions")["positions"]}
    path = ARTIFACTS / f"india-8004-evidence-rollout-{args.session}.json"
    report = {"status": "WAITING_FOR_NORMAL_EXITS", "started_at": now,
              "initial_pid": pid, "tracked_positions": tracked}
    with path.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, default=str)
    try:
        while datetime.now(IST).time() < time(15, 45):
            try:
                before = current(profile, require_closed=True)
                outcomes = request(profile, "/paper/outcomes?limit=1000")["outcomes"]
            except (RuntimeError, OSError):
                sleep(30)
                continue
            report["tracked_outcomes"] = [
                {**row, **reconstructed_excursions(profile, row)} for row in outcomes
                if tracked.get(row["instrument_id"]) == row["opened_at"]]
            report["tracked_net_inr"] = round(sum(row["net_pnl"] for row in report["tracked_outcomes"]), 2)
            if len(report["tracked_outcomes"]) != len(tracked):
                sleep(30)
                continue
            assert_original_listener(profile)
            before = current(profile, require_closed=True)
            report["status"] = "RESTARTING_FLAT_WORKER"
            write_report(path, report)
            powershell(f"Stop-Process -Id {pid} -ErrorAction Stop")
            deadline = monotonic() + 20
            while online(8004) and monotonic() < deadline:
                sleep(.25)
            start(profile)
            deadline = monotonic() + 120
            while monotonic() < deadline:
                try:
                    new_pid = listener(8004)
                    if new_pid is None or new_pid == pid:
                        raise RuntimeError("replacement listener not available")
                    profile["observed_pid"] = new_pid
                    assert_original_listener(profile)
                    after = current(profile)
                    loop = request(profile, "/paper/loop")
                    if (after["identity"] == before["identity"]
                            and after["recovery_halted"] is False
                            and after["protection"] == "HEALTHY"
                            and loop.get("shortlist_provider") == "codex_subscription"
                            and loop.get("state") == "RUNNING"):
                        write_report(ROOT / "config/india-paper-worker-8004.json", profile)
                        report.update(status="DEPLOYED", replacement_pid=new_pid,
                                      protection=after["protection"], equity=after["equity"], loop=loop)
                        break
                except (RuntimeError, OSError, CalledProcessError):
                    pass
                sleep(2)
            else:
                raise RuntimeError("replacement worker health could not be verified")
            break
        else:
            report["status"] = "SAFE_BOUNDARY_NOT_REACHED"
    except Exception as exc:
        report.update(status="BLOCKED_OR_FAILED", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        report["completed_at"] = datetime.now(IST)
        write_report(path, report)


if __name__ == "__main__":
    main()
