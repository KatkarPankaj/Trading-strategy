from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from stockmarket.core.ai.india_watch_lessons import lesson_reader


def test_learning_uses_only_completed_forward_observations_and_caches_the_summary():
    at = datetime(2026, 12, 23, 7, 0, tzinfo=timezone.utc)
    cutoff = at + timedelta(minutes=30)
    rejected = {"candidate_id": "XNSE:LT", "evaluated_at": at.isoformat(),
                "payload": json.dumps({"provenance": {"signal_summary": {
                    "entry_price": 100, "intent": "BUY"}}})}

    def mark(bar_minute, known_minute, price):
        return {"instrument_id": "XNSE:LT", "data_timestamp": (at + timedelta(minutes=bar_minute)).isoformat(),
                "generated_at": (at + timedelta(minutes=known_minute)).isoformat(), "price": price}

    calls = []

    def query(sql, params):
        calls.append(params)
        if "risk_evaluations" in sql:
            return [rejected, rejected]
        return [mark(10, 14, 200), mark(15, 31, 300), mark(20, 25, 99)]

    db = SimpleNamespace(read_snapshot=nullcontext, query=query)
    performance = [{"market": "IN", "currency": "INR", "strategy_id": "ai_plan",
                    "trade_count": 7, "sample_status": "INSUFFICIENT_EVIDENCE",
                    "win_rate": 2 / 7, "net_pnl": -302.37, "exit_reasons": {"STOP_LOSS": 4}}]
    reader = lesson_reader(SimpleNamespace(db=db), SimpleNamespace(performance=lambda *a, **k: performance))
    summary = reader(cutoff)
    assert summary["trades_analyzed"] == 7
    assert summary["sample_status"] == "INSUFFICIENT_SAMPLE"
    assert summary["rejected_forward_checks"] == 1
    assert summary["rejected_forward_favorable"] == 0
    assert reader(cutoff + timedelta(minutes=1)) == summary
    assert len(calls) == 2
