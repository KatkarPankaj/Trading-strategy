"""Read-only, time-bounded advisory evidence from the India paper ledger."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from math import isfinite


def lesson_reader(store, outcomes):
    @lru_cache(maxsize=2)
    def summarize(cutoff):
        since = (cutoff - timedelta(days=30)).isoformat()
        end = cutoff.isoformat()
        with store.db.read_snapshot():
            performance = [row for row in outcomes.performance(cutoff, by_strategy=True)
                           if row["market"] == "IN" and row["currency"] == "INR"]
            rejected = store.db.query(
                """SELECT candidate_id, evaluated_at, payload FROM risk_evaluations
                   WHERE status='REJECTED' AND evaluated_at BETWEEN ? AND ?
                   ORDER BY evaluated_at DESC LIMIT 100""", (since, end))
            later = store.db.query(
                """SELECT instrument_id, data_timestamp, generated_at,
                          json_extract(payload,'$.provenance.evaluation_price') AS price
                   FROM generated_strategy_signals WHERE strategy_name='ai_plan'
                   AND status='SIGNAL_GENERATED' AND generated_at BETWEEN ? AND ?
                   AND data_timestamp IS NOT NULL ORDER BY data_timestamp, generated_at""", (since, end))
        prices = {}
        for row in later:
            price = row["price"]
            completed = datetime.fromisoformat(row["data_timestamp"]) + timedelta(minutes=5)
            known = datetime.fromisoformat(row["generated_at"])
            if isinstance(price, (int, float)) and isfinite(price) and price > 0 and completed <= known <= cutoff:
                prices.setdefault(row["instrument_id"], []).append((completed, known, price))
        comparisons = []
        seen = set()
        for row in reversed(rejected):
            at = datetime.fromisoformat(row["evaluated_at"])
            iid = row["candidate_id"]
            key = iid, int(at.timestamp()) // 900
            if key in seen:
                continue
            data = json.loads(row["payload"]).get("provenance", {}).get("signal_summary", {})
            entry = data.get("entry_price")
            if not isinstance(entry, (int, float)) or not isfinite(entry) or entry <= 0:
                continue
            seen.add(key)
            start, end_window = at + timedelta(minutes=15), at + timedelta(minutes=30)
            mark = next((price for completed, known, price in prices.get(iid, ())
                         if start <= completed <= known <= min(end_window, cutoff)), None)
            if mark is not None:
                direction = -1 if data.get("intent") == "SHORT_SELL" else 1
                comparisons.append(direction * (mark / entry - 1))
        trade_count = sum(row["trade_count"] for row in performance)
        findings = []
        if any(row["net_pnl"] < 0 for row in performance):
            findings.append("The paper sample lost money after costs. Check remaining price room and cite timing evidence.")
        if any(row["exit_reasons"].get("STOP_LOSS") for row in performance):
            findings.append("The paper sample includes stop exits. State the evidence that invalidates each thesis.")
        if comparisons:
            findings.append("Rejected setups have later observed closes. A favorable move alone does not establish an executable trade.")
        if not findings:
            findings.append("Use verified timestamps and keep an unconfirmed trigger conditional.")
        return {
            "as_of": cutoff.isoformat(), "trades_analyzed": trade_count,
            "sample_status": ("DESCRIPTIVE_ONLY" if trade_count >= 30 else "INSUFFICIENT_SAMPLE"),
            "findings": findings,
            "rejected_forward_checks": len(comparisons),
            "rejected_forward_favorable": sum(change > 0 for change in comparisons),
            "strategy_performance": [{k: row[k] for k in (
                "strategy_id", "trade_count", "sample_status", "win_rate", "net_pnl", "exit_reasons")}
                for row in performance],
        }

    def read(at):
        cutoff = datetime.fromtimestamp(int(at.timestamp()) // 900 * 900, timezone.utc)
        return summarize(cutoff)

    return read
