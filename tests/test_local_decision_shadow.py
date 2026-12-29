from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd

from stockmarket.core.ai.local_decision import HybridDecisionShadow, LocalDecisions
from stockmarket.core.data.provider import Quote


def test_hybrid_shadow_keeps_price_local_and_never_submits_plan():
    now = datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc)
    instrument = SimpleNamespace(symbol="TEST", market="IN", tick_size=0.05)
    bars = pd.DataFrame(
        [{"open": 100, "high": 101, "low": 99, "close": 100, "volume": 200}] * 4,
        index=pd.date_range(end=now, periods=4, freq="5min"),
    )
    public_lead = {"symbol": "TEST", "reasoning": "Public catalyst fixture"}
    quote = Quote("XNSE:TEST", 100, now, "upstox", 99.95, 100.05)
    provider = SimpleNamespace(get_ohlcv=lambda *args: bars, get_quote=lambda _: quote)

    def public_research(symbols, as_of, *, market, strategies, diagnostics):
        assert (symbols, as_of, market, strategies) == ({"TEST"}, now, "IN", ["ai_plan"])
        return [public_lead]

    def local_agent(evidence):
        observation = evidence["observations"]["TEST"]
        assert len(observation["bars"]) == 3
        assert observation["ask"] == 100.05
        return LocalDecisions.model_validate({
            "candidates": [{"symbol": "TEST", "direction": "LONG", "confidence": "medium",
                            "reasoning": "Private evaluation fixture",
                            "plan": {"entry_low": 100, "entry_high": 101, "worst_executable_entry": 101,
                                     "target": 103, "stop": 98, "invalidate_last_at": 99,
                                     "holding_minutes": 15, "expires_at": now + timedelta(minutes=5),
                                     "confirmations": [{"kind": "CLOSE_AT_OR_ABOVE", "level": 100}],
                                     "invalidation": ["Support fails"]}}],
            "no_trade_reasons": [],
        })

    shadow = HybridDecisionShadow(public_research, local_agent, provider, {"XNSE:TEST": instrument}, lambda: now)
    diagnostics = {}
    assert shadow({"TEST"}, now, market="IN", strategies=["ai_plan"], diagnostics=diagnostics) == []
    assert diagnostics["hybrid_shadow"]["plans_schema_valid"] == 1
    assert diagnostics["hybrid_shadow"]["entry_checks"] == {"ENTRY_CONDITIONS_MET_AT_OBSERVED_ASK": 1}
    assert "100.05" not in str(diagnostics)
    assert "Private evaluation fixture" not in str(diagnostics)

    provider.get_quote = lambda _: Quote("XNSE:TEST", 100, now - timedelta(minutes=2), "upstox", 99.95, 100.05)
    assert shadow({"TEST"}, now, market="IN", strategies=["ai_plan"], diagnostics=diagnostics) == []
    assert diagnostics["hybrid_shadow"]["plans_schema_valid"] == 0
    assert diagnostics["hybrid_shadow"]["skipped"] == [
        {"symbol": "TEST", "reason": "LOCAL_MARKET_EVIDENCE_UNAVAILABLE"}
    ]


def test_hybrid_limits_local_reads_and_distinguishes_empty_public_research():
    now = datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc)
    symbols = [f"FIXTURE{i}" for i in range(6)]
    instruments = {symbol: SimpleNamespace(symbol=symbol, market="IN") for symbol in symbols}
    leads = [{"symbol": symbol} for symbol in symbols]
    calls = []

    def public_research(*args, diagnostics, **kwargs):
        diagnostics["raw_candidate_count"] = len(leads)
        return leads

    def local_agent(evidence):
        calls.append(list(evidence["observations"]))
        return LocalDecisions(candidates=[], no_trade_reasons=["Fixture"])

    shadow = HybridDecisionShadow(public_research, local_agent, None, instruments, lambda: now)
    shadow._observation = lambda instrument, lead: {"last": 101}
    diagnostics = {}
    assert shadow(set(symbols), now, market="IN", strategies=["ai_plan"], diagnostics=diagnostics) == []
    assert calls == [symbols[:4]]
    assert diagnostics["hybrid_shadow"]["stocks_evaluated"] == 4

    leads.clear()
    assert shadow(set(symbols), now, market="IN", strategies=["ai_plan"], diagnostics=diagnostics) == []
    assert calls == [symbols[:4]]
    assert diagnostics["hybrid_shadow"]["status"] == "NO_VALIDATED_PUBLIC_LEADS"
