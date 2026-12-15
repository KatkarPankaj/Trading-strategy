from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from stockmarket.core.ai.schemas import StockShortlistSchema, TradeReviewSchema
from stockmarket.core.ai.trade_review import (
    available_evidence, compare_replay, discover_from_frozen_evidence, replay_arms, risk_screen,
    wait_deadline, wait_transition,
)
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass


AT = datetime(2026, 12, 8, 7, tzinfo=timezone.utc)
INSTRUMENT = default_markets().get("IN").instrument(
    "TEST", mic="XNSE", asset_class=AssetClass.EQUITY, tick_size=0.05)


def review(**updates):
    return TradeReviewSchema.model_validate({
        "recommendation": "APPROVE", "confidence": .6, "reasoning": "Test setup",
        "entry": 100, "stop": 99, "target": 102, **updates,
    })


def test_risk_screen_allows_only_an_unchanged_timely_approved_bracket():
    risk = {
        "status": "RISK_APPROVED",
        "decision": {"status": "APPROVED", "timestamp": AT.isoformat()},
        "trade_proposal": {
            "instrument_id": INSTRUMENT.instrument_id, "generation_id": "setup", "intent": "BUY",
            "created_at": AT.isoformat(), "entry_price": 100, "target_price": 102, "stop_price": 99,
        },
    }

    def check(result, current=risk, decision_at=AT):
        return risk_screen(result, INSTRUMENT, current, generation_id="setup", decision_at=decision_at)

    assert check(review()) == "MATCHES_RISK_APPROVED_PROPOSAL"
    assert check(review(stop=98)) == "CHANGED_BRACKET_REQUIRES_NEW_RISK_EVALUATION"
    assert check(review(stop=100.05)) == "INVALID_BRACKET"
    assert check(review(target=102.01)) == "INVALID_PRICE_TICK"
    assert check(review(), {**risk, "status": "RISK_REJECTED"}) == "DETERMINISTIC_RISK_BLOCKED"
    assert check(review(), decision_at=AT - timedelta(seconds=1)) == "DETERMINISTIC_RISK_BLOCKED"
    assert check(review(recommendation="WAIT")) == "STAND_ASIDE"
    with pytest.raises(ValidationError):
        review(stop=None)


def test_archive_matching_excludes_late_evidence_and_retroactive_reviews():
    iid = INSTRUMENT.instrument_id
    record = {"published_at": AT, "observed_at": AT, "available_at": AT, "rank": 1, "instrument_id": iid}
    future = {**record, "instrument_id": "LATE", "available_at": AT + timedelta(seconds=1)}
    revised = {**record, "revision_available_at": AT + timedelta(days=1)}
    assert available_evidence([future, revised, record], AT) == [record]
    observation = {
        "instrument_id": iid, "decision_at": AT, "review_available_at": AT,
        "generation_id": "setup", "status": "REVIEWED", "measurement": "RETROSPECTIVE_SHADOW",
        "risk_screen": "MATCHES_RISK_APPROVED_PROPOSAL", "recommendation": {"recommendation": "APPROVE"},
    }
    historical = replay_arms(["CONTROL"], [record], [observation], cutoff=AT, setup_ids={iid: "setup"})
    assert historical["status"] == "INCOMPLETE_TRADE_REVIEW_ARCHIVE"
    prospective = replay_arms(["CONTROL"], [record], [{**observation, "measurement": "PROSPECTIVE_SHADOW"}],
                              cutoff=AT, setup_ids={iid: "setup"})
    assert prospective["status"] == "MATCHED"

    policy = {"slippage_bps": 20, "daily_loss_inr": 2000}
    calls = []

    def simulate(baskets, settings):
        calls.append((baskets, settings))
        return {"trades": 0, "net": 0}

    comparison = compare_replay([historical, prospective], simulate=simulate, execution_policy=policy)
    assert comparison["matched_decisions"] == comparison["excluded_decisions"] == 1
    assert len(calls) == 3 and all(settings == policy for _, settings in calls)
    assert calls[2][0][0]["candidates"] == [{"instrument_id": iid, "generation_id": "setup"}]


def test_historical_discovery_sends_only_approved_available_excerpts():
    iid = INSTRUMENT.instrument_id
    evidence = {"evidence_id": "public", "instrument_id": iid, "published_at": AT, "observed_at": AT,
                "available_at": AT, "excerpt": "available public catalyst", "ai_export_allowed": True}
    records = [evidence, {**evidence, "evidence_id": "future", "excerpt": "future-data",
                          "available_at": AT + timedelta(seconds=1)},
               {**evidence, "evidence_id": "licensed", "excerpt": "restricted-data", "ai_export_allowed": False}]
    ranked = StockShortlistSchema.model_validate({
        "market": "IN", "session": "2026-12-08", "data_gaps": [],
        "candidates": [{"instrument_id": iid, "rank": 1, "directional_bias": "BULLISH",
                        "evidence_ids": ["public"], "rationale": "Current catalyst"}],
    })

    class Analyst:
        def analyze(self, task, content):
            assert task == "stock_shortlist"
            assert "available public catalyst" in content
            assert "future-data" not in content and "restricted-data" not in content
            return SimpleNamespace(ok=True, output=ranked, prompt_hash="prompt")

    result = discover_from_frozen_evidence(Analyst(), records, cutoff=AT)
    assert result["measurement"] == "HISTORICAL_RECONSTRUCTION"
    assert result["candidates"][0]["instrument_id"] == iid


def test_wait_is_reassessed_only_after_fresh_completed_in_bracket_evidence():
    start = AT.replace(minute=2)
    record = {"bar_at": AT - timedelta(minutes=5), "expires_at": wait_deadline(start),
              "setup": {"intent": "BUY"}}
    assert wait_transition(record, at=start, bar_at=AT - timedelta(minutes=5), price=100,
                           stop=99, target=102) == "WAITING_FOR_NEW_BAR"
    assert wait_transition(record, at=start, bar_at=AT, price=100,
                           stop=99, target=102) == "WAITING_FOR_BAR_CLOSE"
    assert wait_transition(record, at=AT + timedelta(minutes=5), bar_at=AT,
                           stop=99, target=102) == "WAITING_FOR_VALID_PRICE"
    assert wait_transition(record, at=AT + timedelta(minutes=5), bar_at=AT, price=100,
                           stop=99, target=102) == "REASSESS"
    assert wait_transition(record, at=start, price=102, stop=99, target=102) == "INVALIDATED_PRICE"
    assert wait_transition(record, at=start, intent="SHORT_SELL") == "INVALIDATED_DIRECTION"
    assert wait_transition(record, at=AT + timedelta(minutes=15), bar_at=AT, price=100,
                           stop=99, target=102) == "EXPIRED"
    assert risk_screen(review(recommendation="REJECT"), INSTRUMENT, {},
                       generation_id="setup", decision_at=start) == "STAND_ASIDE"
