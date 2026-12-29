from datetime import UTC, datetime, time, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pandas as pd

from scripts.ai_plan_paper_research import run
from stockmarket.core.ai.codex_shortlist import CodexShortlist
from stockmarket.core.ai.trading_plan import TradingPlan
from stockmarket.core.ai.relative_plan import direct_plan, relative_plan
from stockmarket.core.data.provider import Quote
from stockmarket.core.persistence import SQLiteDatabase, Store, migrate
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass
from stockmarket.core.market_session import MarketSession
from stockmarket.core.strategies.ai_plan import AIPlanStrategy


NOW = datetime(2026, 12, 15, 6, tzinfo=UTC)


def test_direct_intraday_plan_uses_local_stop_without_public_price_or_target():
    candidate = {"decision": "BUY", "expires_at": (NOW + timedelta(minutes=10)).isoformat()}
    instrument = SimpleNamespace(tick_size=.05, shortable=False)
    provider = SimpleNamespace(get_quote=lambda _: Quote("XNSE:LT", 100, NOW, "upstox", 99.95, 100.05))
    result, reason = direct_plan(candidate, instrument, provider, lambda: NOW, slippage_bps=20)
    assert reason is None and result.target is None and result.stop == 99.60
    assert direct_plan(candidate, instrument, provider, lambda: NOW + timedelta(seconds=31),
                       slippage_bps=20)[1] == "UPSTOX_BOOK_UNAVAILABLE_OR_STALE"
    assert direct_plan({**candidate, "decision": "SELL"}, instrument, provider, lambda: NOW,
                       slippage_bps=20) == (None, "AI_SELL")


@pytest.mark.parametrize("target_pct, fallback, expected", [(None, 2.5, 102.05), (2, 2.5, 102.35), (None, 0, None)])
def test_india_direct_entry_requires_valid_ai_or_deterministic_target(target_pct, fallback, expected):
    instrument = default_markets().get("IN").instrument(
        "LT", mic="XNSE", asset_class=AssetClass.EQUITY, tick_size=.05)
    session = MarketSession("Asia/Kolkata", time(9, 15), time(9, 30), time(15), time(15, 20), time(15, 30))
    quote = Quote("XNSE:LT", 100, NOW, "upstox", 99.95, 100.05)
    candidate = {"decision": "BUY", "direction": "LONG", "target_pct": target_pct,
                 "expires_at": (NOW + timedelta(minutes=10)).isoformat()}
    plan, reason = direct_plan(candidate, instrument, SimpleNamespace(get_quote=lambda _: quote),
                               lambda: NOW, slippage_bps=20)
    assert reason is None
    bars = pd.DataFrame({"close": [100.]}, index=[NOW - timedelta(minutes=5)])
    signal = AIPlanStrategy(require_profit_exit=True, fallback_reward_risk=fallback).evaluate(
        instrument, bars, session, as_of=NOW, candidate={**candidate, "plan": plan.model_dump()}, quote=quote)
    if expected is None:
        assert signal.reasons == ("AI_PLAN_TARGET_REQUIRED",)
    else:
        assert signal.intent.is_entry
        assert signal.take_profit == pytest.approx(expected)


def test_relative_plan_requires_completed_breakout_volume_and_fresh_book():
    instrument = SimpleNamespace(tick_size=.05, shortable=False)
    bars = pd.DataFrame(
        {"high": [100, 100, 100, 100.3, 110],
         "low": [99, 99, 99, 99.9, 100],
         "close": [99.8, 99.8, 99.8, 100.1, 110],
         "volume": [100, 100, 100, 200, 1000]},
        index=pd.date_range(end=NOW, freq="5min", periods=5),
    )
    candidate = {"decision": "BUY", "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
                 "relative_volume_min": 1.5, "max_chase_pct": .5, "target_pct": 2, "stop_pct": .5,
                 "holding_minutes": 20, "failure_conditions": ["Breakout fails"]}
    provider = SimpleNamespace(get_ohlcv=lambda *args: bars, get_quote=lambda _: Quote(
        "XNSE:LT", 100.1, NOW, "upstox", 100.05, 100.1))
    p, reason = relative_plan(candidate, instrument, provider, lambda: NOW, slippage_bps=20)
    assert reason is None
    assert (p.entry_low, p.entry_high, p.target, p.stop) == (100, 100.5, 102.1, 99.6)
    provider.get_quote = lambda _: Quote("XNSE:LT", 101, NOW, "upstox", 100.95, 101)
    assert relative_plan(candidate, instrument, provider, lambda: NOW, slippage_bps=20)[1] == "RELATIVE_MOVE_EXCESSIVE"
    provider.get_quote = lambda _: Quote("XNSE:LT", 100.1, NOW - timedelta(seconds=31), "upstox", 100, 100.1)
    assert relative_plan(candidate, instrument, provider, lambda: NOW, slippage_bps=20)[1] == "UPSTOX_BOOK_UNAVAILABLE_OR_STALE"
    assert relative_plan({**candidate, "decision": "WAIT"}, instrument, provider, lambda: NOW,
                         slippage_bps=20) == (None, "AI_WAIT")


def plan():
    return TradingPlan(
        entry_low=100, entry_high=102, worst_executable_entry=101,
        target=105, stop=97, holding_minutes=30, expires_at=NOW + timedelta(minutes=10),
        confirmations=[{"kind": "LAST_AT_OR_ABOVE", "level": 100}],
        invalidation=["Breakout fails"], invalidate_last_at=98)


def test_entry_plan_uses_fresh_executable_price_and_cutoff():
    candidate = plan()
    args = dict(direction="LONG", now=NOW, cutoff=NOW + timedelta(minutes=1),
                quote_at=NOW, last=100.5, executable=101, quote_limit=timedelta(seconds=10))
    assert candidate.entry_blocker(**args) is None
    assert candidate.entry_blocker(**{**args, "executable": 101.01}) == "AI_PLAN_EXECUTABLE_PRICE_OUTSIDE_RANGE"
    assert candidate.entry_blocker(**{**args, "cutoff": NOW}) == "AI_PLAN_EXPIRED"
    assert candidate.entry_blocker(**{**args, "quote_at": NOW - timedelta(seconds=11)}) == "AI_PLAN_QUOTE_UNAVAILABLE"
    assert candidate.entry_blocker(**{**args, "last": 98}) == "AI_PLAN_INVALIDATED"


def test_short_uses_executable_price_floor():
    candidate = TradingPlan.model_validate({
        **plan().model_dump(), "target": 96, "stop": 105, "invalidate_last_at": 104,
        "confirmations": [{"kind": "LAST_AT_OR_BELOW", "level": 102}],
    })
    assert candidate.bracket_valid("SHORT")
    args = dict(direction="SHORT", now=NOW, cutoff=NOW + timedelta(minutes=1),
                quote_at=NOW, last=101, executable=100.99, quote_limit=timedelta(seconds=10))
    assert candidate.entry_blocker(**args) == "AI_PLAN_EXECUTABLE_PRICE_OUTSIDE_RANGE"


def test_after_cost_admission_uses_python_loss_budget():
    reason, costs = plan().after_cost_entry(
        direction="LONG", bid=100, ask=100.1, quantity=10, slippage=.002,
        fee_estimator=lambda qty, price, sell: 1, stop_stress_bps=40, minimum_net_reward_risk=0,
        loss_budget=1, short_allowed=False, now=NOW, cutoff=NOW + timedelta(minutes=1),
        quote_at=NOW, last=100.05, quote_limit=timedelta(seconds=10))
    assert reason == "AI_PLAN_LOSS_BUDGET_EXCEEDED"
    assert costs["net_pnl"] > 0 and costs["stressed_net_stop_loss"] > 1


def test_research_ledger_persists_no_trade_and_deduplicates_after_reopen(tmp_path):
    path = str(tmp_path / "plans.db")
    calls = []

    def empty(*args, **kwargs):
        calls.append(kwargs["market"])
        return []

    first = SQLiteDatabase(path)
    migrate(first)
    try:
        assert run("IN", {"LT"}, NOW, Store(first), empty)["status"] == "NO_TRADE"
    finally:
        first.close()
    second = SQLiteDatabase(path)
    try:
        assert run("IN", {"LT"}, NOW, Store(second), empty)["status"] == "ALREADY_RECORDED"
        assert calls == ["IN"]
    finally:
        second.close()


@pytest.mark.parametrize(("market", "symbol", "assistant"), [("IN", "LT", False), ("US", "AAPL", False),
                                                            ("IN", "LT", True)])
def test_subscription_plan_mode_keeps_public_plan_and_rejects_expired_plan(monkeypatch, tmp_path, market, symbol,
                                                                         assistant):
    now = datetime.now(UTC)
    example = plan().model_copy(update={"expires_at": now + timedelta(minutes=5)})
    row = {
        "symbol": symbol, "direction": "LONG", "confidence": "medium", "strategy": "ai_plan",
        "reasoning": "Publicly sourced catalyst", "sources": [
            {"url": "https://example.com/announcement", "observed_at": now.isoformat()}],
        "plan": example.model_dump(mode="json"),
    }
    if assistant:
        row.pop("plan")
        row.update(decision="BUY", entry_condition="BREAKOUT", target_pct=2, stop_pct=.4,
                   relative_volume_min=1.5, max_chase_pct=.5, holding_minutes=30,
                   expires_at=example.expires_at.isoformat(), catalyst_source=row["sources"][0],
                   level_rationale="Fixture", failure_conditions=["Breakout fails"])
        expired = {**row, "expires_at": (now - timedelta(seconds=1)).isoformat()}
        short = {**row, "direction": "SHORT", "decision": "SHORT", "entry_condition": "BREAKDOWN"}
    else:
        expired = {**row, "plan": {**row["plan"], "expires_at": (now - timedelta(seconds=1)).isoformat()}}
        short = {**row, "direction": "SHORT", "plan": {
            **row["plan"], "target": 95, "stop": 106, "invalidate_last_at": 104}}

    def fake_cli(args, **kwargs):
        assert not any(name in kwargs["env"] for name in ("UPSTOX_ANALYTICS_TOKEN", "KITE_API_KEY"))
        if args[1] == "login":
            return SimpleNamespace(returncode=0, stdout="Logged in using ChatGPT", stderr="")
        Path(args[args.index("--output-last-message") + 1]).write_text(
            json.dumps({"candidates": [expired, short, row], "no_trade_reasons": []}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setenv("UPSTOX_ANALYTICS_TOKEN", "fixture-only")
    monkeypatch.setenv("KITE_API_KEY", "fixture-only")
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.subprocess.run", fake_cli)
    details = {}
    picks = CodexShortlist(plan_mode=True, use_paper_learning=False, shortable_symbols=set(),
                           assistant_mode=assistant)(
        {symbol}, now, market=market, strategies=["ai_plan"], diagnostics=details)
    assert len(picks) == 1
    if assistant:
        assert picks[0]["decision"] == "BUY" and picks[0]["target_pct"] == 2
        assert "public_price" not in picks[0] and "plan" not in picks[0]
    else:
        assert picks[0]["plan"]["worst_executable_entry"] == 101
    assert details["rejected_candidates"] == [
        {"symbol": symbol, "reasons": ["PLAN_INVALID_EXPIRY"]},
        {"symbol": symbol, "reasons": ["PLAN_DIRECTION_UNAVAILABLE"]},
    ]
