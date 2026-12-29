from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd

from stockmarket.core.ai import india_watch_replay as review


def test_replay_uses_only_newly_completed_candles_and_next_open(monkeypatch):
    start = datetime(2026, 12, 23, 4, tzinfo=timezone.utc)
    frame = pd.DataFrame(
        {"open": [100, 100, 100, 101], "high": [101, 101, 101, 112],
         "low": [99, 99, 99, 85], "close": [100, 100, 100, 101], "volume": [100] * 4},
        index=pd.date_range(start, periods=4, freq="5min"))
    used = []

    def trigger(candidate, bars, session, at, *, volume_threshold):
        used.append((list(bars.index), at, volume_threshold))
        return None

    monkeypatch.setattr(review, "watch_condition", trigger)
    session = SimpleNamespace(is_before_entry_cutoff=lambda at: True)
    candidate = {"decision": "WATCH", "direction": "LONG", "target_pct": 10,
                 "available_at": start.isoformat(),
                 "rejected_at": (start + 2 * review.STEP).isoformat(),
                 "expires_at": (start + 4 * review.STEP).isoformat()}
    result = review.replay(candidate, frame, session, start + 4 * review.STEP,
                           (1.5, .1, .001, 0), budget=25000, lot=1, stress_bps=40, fallback_rr=2.5)
    assert used == [(list(frame.index[:3]), frame.index[3], 1.5)]
    assert result["exit_reason"] == "STOP"
    assert result["net_pnl"] < 0


def test_state_classification_and_advisory_decisions():
    at = datetime(2026, 12, 23, 4, tzinfo=timezone.utc)
    later = at + timedelta(minutes=5)
    assert review.opportunity_state(at, at, None) == "EXPIRED"
    assert review.opportunity_state(at, later, at) == "SUPERSEDED"
    assert review.opportunity_state(at, later, later, filled=True) == "ALREADY_EXECUTED"
    assert review.opportunity_state(at, later, later) == "LIVE_STATE_MISMATCH"
    traces = [{"candidate_id": "entry", "final_status": "SUBMITTED", "signal_result": {"intent": "BUY"}},
              {"candidate_id": "waiting", "rejection_code": "AI_WATCH_VOLUME_UNCONFIRMED"},
              {"candidate_id": "rejected", "rejection_code": "STRESSED_REWARD_RISK_BELOW_2",
               "signal_result": {"intent": "BUY"}}]
    exits = [{"instrument_id": "exit", "status": "FILLED", "side": "SELL", "trigger_reason": "TARGET"}]
    assert {key: row["action"] for key, row in review.local_proposals(traces, exits).items()} == {
        "entry": "BUY", "waiting": "HOLD", "rejected": "NO_TRADE", "exit": "SELL"}


def test_invalid_state_requires_evidence_of_a_blocked_later_bar():
    at = datetime(2026, 12, 23, 4, tzinfo=timezone.utc)
    row = {"signal": {"signal": {"intent": "BUY"}, "provenance": {"data_timestamp": at.isoformat()}},
           "decision_trace": {"rejection_code": "MIN_NET_REWARD_RISK_NOT_MET"}}
    assert review._active_state(row, at + review.STEP) == "AWAITING_NEW_COMPLETED_BAR"
    assert review._active_state(row, at + 2 * review.STEP) == "WORKFLOW_DEFECT_REEVALUATION_BLOCKED"
    row["signal"]["signal"] = {"intent": "NO_TRADE", "reasons": ["AI_PLAN_ENTRY_CUTOFF"]}
    assert review._active_state(row, at + 2 * review.STEP) == "ENTRY_CUTOFF_REACHED"
    assert review._active_state(None, at) == "UNCLASSIFIED_ACTIVE_STATE_MISMATCH"
