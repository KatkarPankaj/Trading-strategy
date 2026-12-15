from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pandas as pd

from scripts import india_market_opportunity_audit as audit
from scripts.india_market_opportunity_audit import IST, compare, market_window, replay, schedule
from stockmarket.core.ai.market_audit_learning import audit_guidance
from stockmarket.core.models import TradeIntent


def session(hour, minute):
    return datetime(2026, 12, 9, hour, minute, tzinfo=IST)


def test_schedule_aligns_with_india_session_and_close():
    assert schedule(session(9, 44)) is None
    assert schedule(session(9, 46)) == session(9, 45)
    assert schedule(session(11, 17)) == session(11, 15)
    assert schedule(session(15, 30)) == session(15, 15)
    assert schedule(session(15, 31)) == session(15, 30)
    assert schedule(session(11, 17) + timedelta(days=3)) is None


def test_window_does_not_read_cutoff_candle_and_requires_two_closes():
    start = session(10, 45)
    end = session(11, 15)
    index = pd.date_range(start, end, freq="min")
    frame = pd.DataFrame({"open": 100., "high": 101., "low": 99., "close": 100., "volume": 100.}, index=index)
    frame.loc[session(11, 12):session(11, 14), "close"] = 101.
    frame.loc[end, "close"] = 50.
    row = market_window(frame, start, end)
    assert row["move_pct"] == 1
    assert row["detected_at"] == session(11, 14).isoformat()
    assert market_window(frame.drop(session(11, 13)), start, end) is None


def test_market_clock_normalizes_naive_fixed_offset_and_utc():
    from datetime import UTC

    start, end = session(11, 45), session(12, 15)
    index = pd.date_range(start, end, freq="min")
    frame = pd.DataFrame({"open": 100., "high": 102., "low": 99., "close": 101., "volume": 100.}, index=index)
    expected = market_window(frame, start, end)
    fixed = datetime.fromisoformat(start.isoformat())
    assert market_window(frame, fixed, end.astimezone(UTC)) == expected
    assert market_window(frame.tz_convert(UTC), fixed, end) == expected
    assert market_window(frame.tz_localize(None), start.replace(tzinfo=None), end) == expected
    assert audit.ledger_time("2026-12-09T06:15:00") == start
    assert audit.india_time("2026-12-09T11:45:00") == start


def test_shortlist_requires_strictly_prior_evidence():
    onset = session(11, 2)
    row = {"detected_at": onset.isoformat(), "direction": "SHORT"}
    coincident = {(onset.isoformat(), "SHORT")}
    assert compare(row, coincident, {}, True)["late"]
    earlier = {((onset - timedelta(minutes=1)).isoformat(), "LONG")}
    result = compare(row, earlier | coincident, {}, True)
    assert result["before_detection"]
    assert result["correct_before_detection"] is False


def test_only_allowlisted_available_learning_reaches_prompts(tmp_path):
    (tmp_path / "learning.json").write_text(json.dumps({
        "available_at": session(11, 16).isoformat(),
        "validated_checks": ["late_shortlist", "broker observations"],
    }), encoding="utf-8")
    assert not audit_guidance(session(11, 15), tmp_path)
    assert len(audit_guidance(session(11, 17), tmp_path)) == 1
    (tmp_path / "learning.json").write_text(json.dumps({
        "available_at": session(11, 18).isoformat(),
        "validated_checks": ["direction_mismatch"],
    }), encoding="utf-8")
    assert "direction" in audit_guidance(session(11, 19), tmp_path)[0]


def test_shadow_uses_common_future_window_and_matched_sizes(monkeypatch):
    def score(picks, frames, instrument_for, start, end):
        assert start == session(11, 20)
        assert end == session(11, 45)
        return [pick["symbol"] for pick in picks]

    monkeypatch.setattr(audit, "score_shortlist", score)
    result = audit.compare_shortlists(
        {"ready_at": session(11, 17).isoformat(), "learning_ids": ["discovery_gap"],
         "candidates": [{"symbol": "B"}, {"symbol": "C"}]},
        [{"ready_at": session(11, 15).isoformat(), "candidates": [{"symbol": "A"}]},
         {"ready_at": session(11, 18).isoformat(), "candidates": [{"symbol": "FUTURE"}]}],
        {}, None, session(11, 45),
    )
    assert result["nifty50"] == ["A"]
    assert result["nifty200"] == ["B"]
    assert result["nifty200_learning_ids"] == ["discovery_gap"]
    assert result["nifty50_learning_ids"] is None


def test_matched_archived_offset_and_zoneinfo_execute_real_window(monkeypatch):
    ready, end = session(11, 48), session(12, 15)
    index = pd.date_range(session(11, 50), end, freq="min", inclusive="left")
    frame = pd.DataFrame({"open": 100., "high": 102., "low": 99., "close": 100., "volume": 1.}, index=index)
    pick = {"symbol": "TEST", "direction": "LONG"}
    monkeypatch.setattr(audit, "replay", lambda *_: {})
    result = audit.compare_shortlists(
        {"ready_at": ready.isoformat(), "candidates": [pick]},
        [{"ready_at": "2026-12-09T11:45:00", "candidates": [pick]}],
        {"TEST": frame}, lambda _: None, end,
    )
    assert result["nifty50"]["scored"] == result["nifty200"]["scored"] == 1


def test_eod_missed_trades_deduplicate_and_group_by_sector():
    trade = {"symbol": "ABC", "entry": "11:20", "exit": "11:25", "side": "LONG",
             "net": 12.5, "strategy": "orb_vwap", "in_trading_universe": False}
    item = {"cutoff": session(11, 45).isoformat(), "counterfactual": {"profitable_examples": [trade]},
            "real_market": {"examples": {"ABC": {"sector": "Industrials"}}}}
    out = audit.recurring_metrics([item, item])
    assert out["missed_examples"] == 1
    assert out["modeled_independent_net_inr"] == 12.5
    assert out["recurring_by"]["sector"]["Industrials"] == 1
    assert out["recurring_by"]["rejection_reason"]["OUTSIDE_EXECUTION_UNIVERSE"] == 1


def test_local_watchlist_is_capped_and_has_no_learning_attribution():
    base = {"relative_to_nifty_pct_points": 0.8, "relative_volume": 2,
            "breakout_at": session(11, 12).isoformat(), "detected_at": None, "direction": "LONG"}
    market = {f"S{i:02}": base for i in range(28)}
    market["WRONG_DIRECTION"] = dict(base, direction="SHORT")
    watchlist = audit.local_shadow(market, set(market), session(11, 15), session(11, 16))
    assert len(watchlist["candidates"]) == 25
    assert watchlist["candidates"][0]["symbol"] == "S00"
    assert watchlist["source"] == "LOCAL_MARKET_ONLY"
    assert watchlist["learning_ids"] is None


def test_request_receipt_scores_once_with_fifteen_completed_minutes(monkeypatch):
    batches = [{
        "run_id": "run", "ready_at": session(11, 12).isoformat(), "status": "RESEARCH_COMPLETE",
        "learning_ids": ["late_shortlist"], "learning_receipt": {"snapshot": "fixture"}, "candidates": [],
    }]
    evaluated = []

    def score(picks, frames, instrument_for, start, end):
        evaluated.append((start, end))
        return {"scored": 0}

    monkeypatch.setattr(audit, "score_shortlist", score)
    first = audit.research_receipts(batches, {}, None, session(10, 45), session(11, 15))
    second = audit.research_receipts(batches, {}, None, session(11, 15), session(11, 45))
    assert first[0]["forward_result"] is None
    assert second[0]["learning_use"] == "SNAPSHOT_RECORDED"
    assert evaluated == [(session(11, 15), session(11, 30))]


def test_end_of_day_report_handles_sessions_with_no_evidence(tmp_path):
    audit.persist(tmp_path, {
        "cutoff": session(15, 30).isoformat(), "available_at": session(15, 33).isoformat(),
        "status": "PARTIAL_MARKET_COVERAGE",
        "synthetic": {"counts": {}, "rejections": {}, "strategies": {}},
        "real_market": {"examples": {}}, "counterfactual": {"profitable_examples": []},
        "learning": {"sample_counts": {}},
    })
    payload = json.loads((tmp_path / "eod-2026-12-09.json").read_text())
    assert payload["windows_recorded"] == 1
    assert payload["close_findings"]["strategy_conditions"] == []
    assert "No closed modeled examples" in (tmp_path / "eod-2026-12-09.txt").read_text(encoding="utf-8")


def test_audit_json_serializes_pandas_numpy_scalars_without_allowing_nan(tmp_path):
    import numpy as np
    import pytest

    path = tmp_path / "report.json"
    audit.write_json(path, {"count": np.int64(7), "qualified": np.bool_(True)})
    assert json.loads(path.read_text()) == {"count": 7, "qualified": True}
    with pytest.raises(ValueError):
        audit.write_json(path, {"invalid": np.float64("nan")})
    assert json.loads(path.read_text())["count"] == 7


def test_research_entry_evidence_excludes_fill_and_future_bars():
    at = session(11, 50)
    index = pd.date_range(at - timedelta(minutes=35), at + timedelta(minutes=1), freq="min")
    candles = pd.DataFrame({"high": 101., "low": 99., "close": 100., "volume": 100.}, index=index)
    candles.loc[at:, "close"] = 110.
    assert audit.entry_evidence(candles, at, 1) == {"breakout": False, "relative_volume": 1.0}
    candles.loc[at - timedelta(minutes=5):at - timedelta(minutes=1), ["close", "volume"]] = [102., 150.]
    assert audit.entry_evidence(candles, at, 1) == {"breakout": True, "relative_volume": 1.5}


def test_allocation_shortlist_requires_pre_window_provenance():
    start = session(12, 15)
    ready = session(12, 0).isoformat()
    recorded = {"measurement": "SCHEDULED_AUDIT", "available_at": ready,
                "nifty200_shadow": {"ready_at": ready, "candidates": [{"symbol": "CIPLA"}]}}
    late = dict(recorded, available_at=session(12, 16).isoformat())
    assert audit.allocation_shortlist(iter([recorded, late, {}]), start) == {"CIPLA"}
    assert audit.allocation_shortlist(iter([late, {}]), start) == set()


def test_replay_proposal_precedes_fill_and_exit(monkeypatch):
    from dataclasses import make_dataclass

    Instrument = make_dataclass("Instrument", [("shortable", bool), ("lot_size", int)])
    start, end = session(9, 45), session(9, 49)
    index = pd.date_range(session(9, 15), end, freq="min")
    frame = pd.DataFrame({"open": 100., "high": 100.4, "low": 99.9, "close": 100., "volume": 100.},
                         index=index)
    frame.loc[session(9, 46), "high"] = 101.5
    frame.loc[end, "open"] = 1_000.
    signal = SimpleNamespace(intent=TradeIntent.BUY, entry_price=100., stop_loss=99., take_profit=101.)

    def evaluate(instrument, history, market_session, *, as_of):
        assert history.index[-1] == as_of - timedelta(minutes=5)
        return signal

    monkeypatch.setattr(audit, "STRATEGIES", {"test": SimpleNamespace(evaluate=evaluate)})
    monkeypatch.setattr(audit, "size_position", lambda *args, **kwargs: SimpleNamespace(quantity=10))
    result = replay(frame, Instrument(False, 1), datetime.fromisoformat(start.isoformat()),
                    datetime.fromisoformat(end.isoformat()))["test"]
    trade = result["trade"]
    assert (trade["signal"], trade["entry"], trade["exit"]) == ("09:45", "09:46", "09:47")
    assert trade["result"] == "target"
    assert trade["net"] < 0
    assert audit.india_time(result["allocation"]["entry"]) == session(9, 46)
    assert audit.india_time(result["allocation"]["exit"]) == session(9, 47)
    costs = trade["entry_economics"]["costs"]
    fees_and_slippage = sum(value for name, value in costs.items() if name != "broker_reference_gross")
    assert trade["net"] == round(costs["broker_reference_gross"] - fees_and_slippage, 2)
