from datetime import datetime, timezone

from scripts.india_reviewer_audit import adjudicate, metrics


def entry():
    return {"entry_at": "2026-12-09T06:17:22+00:00", "generation_id": "exact",
            "instrument_id": "XNSE:TEST", "strategy": "orb_vwap", "intent": "SHORT_SELL",
            "entry_price": 799.3, "stop_price": 802.5, "target_price": 792.9}


def review(label, *, at="2026-12-09T06:17:10+00:00"):
    return {"decision_at": "2026-12-09T06:16:52+00:00", "review_available_at": at,
            "expires_at": "2026-12-09T06:30:00+00:00", "generation_id": "exact",
            "instrument_id": "XNSE:TEST", "measurement": "PROSPECTIVE_SHADOW", "status": "REVIEWED",
            "setup": {"strategy": "orb_vwap", "intent": "SHORT_SELL",
                      "entry": 799.3, "stop": 802.5, "target": 792.9},
            "recommendation": {"recommendation": label},
            "risk_screen": "MATCHES_RISK_APPROVED_PROPOSAL"}


CUTOFF = datetime(2026, 12, 9, 6, 45, tzinfo=timezone.utc)


def test_only_exact_timely_prospective_review_can_match_execution():
    examples = [review("APPROVE", at="2026-12-09T06:17:23+00:00"),
                dict(review("APPROVE"), generation_id="other"),
                dict(review("APPROVE"), measurement="RETROSPECTIVE_SHADOW")]
    row = adjudicate(entry(), examples, [], CUTOFF)
    assert row["decision"] == "NO_TIMELY_REVIEW"
    assert row["late_exact_review"]
    assert adjudicate(entry(), [review("APPROVE")], [], CUTOFF)["counterfactual"] == "RETAIN_RECORDED_FILL"


def test_wait_defers_and_reject_blocks_without_bypassing_deterministic_risk():
    transition = {"generation_id": "exact", "state": "EXPIRED", "at": "2026-12-09T06:30:00+00:00"}
    row = adjudicate(entry(), [review("WAIT")], [transition], CUTOFF)
    assert row["counterfactual"] == "DELAYED_NO_PROVEN_FILL"
    assert row["delay_observed_seconds"] == 758
    assert adjudicate(entry(), [review("REJECT")], [], CUTOFF)["counterfactual"] == "BLOCKED_BY_REVIEW"
    blocked = dict(review("APPROVE"), risk_screen="DETERMINISTIC_RISK_BLOCKED")
    assert adjudicate(entry(), [blocked], [], CUTOFF)["counterfactual"] == "BLOCKED_BY_RISK"


def test_metrics_include_winners_and_losers_and_exclude_unclosed_rows():
    result = metrics([
        {"closed_at": "2026-12-09T06:30:00+00:00", "net_pnl": -249.46},
        {"closed_at": None, "net_pnl": None},
        {"closed_at": "2026-12-09T06:20:00+00:00", "net_pnl": 56.41},
        {"closed_at": "2026-12-09T06:19:00+00:00", "net_pnl": 50.18},
    ])
    assert result == {"closed_trades": 3, "winners": 2, "losers": 1, "net_inr": -142.87,
                      "net_expectancy_inr": -47.62, "profit_factor": .427, "realized_drawdown_inr": 249.46}

def test_discovery_rejects_future_approval_stale_signal_and_changed_bracket():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from scripts.india_trade_shadow_replay import discovery_risk_matches

    bar = datetime(2026, 12, 11, 4, 30, tzinfo=timezone.utc)
    signal = SimpleNamespace(timestamp=bar, entry_price=100, stop_loss=99, take_profit=102)
    proposal = {"entry_price": 100, "stop_price": 99, "target_price": 102}
    ready = bar + timedelta(minutes=5)
    assert discovery_risk_matches(signal, proposal, ready, ready + timedelta(seconds=5))
    assert not discovery_risk_matches(signal, proposal, ready, ready - timedelta(seconds=1))
    assert not discovery_risk_matches(signal, proposal, ready, bar + timedelta(minutes=10))
    assert not discovery_risk_matches(signal, dict(proposal, stop_price=98), ready, ready)

def test_discovery_approval_must_precede_submission_and_match_bracket():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from scripts.india_trade_shadow_replay import timely_discovery_approval
    from stockmarket.core.models import TradeIntent

    bar = datetime(2026, 12, 11, 4, 30, tzinfo=timezone.utc)
    requested = bar + timedelta(minutes=5)
    available = requested + timedelta(seconds=10)
    expiry = bar + timedelta(minutes=10)
    signal = SimpleNamespace(timestamp=bar, strategy="orb_vwap", intent=TradeIntent.BUY,
                             entry_price=100, stop_loss=99, take_profit=102)
    review = {"key": ["batch", "XNSE:CIPLA", "orb_vwap", "BUY", bar.isoformat()],
              "requested_at": requested.isoformat(), "available_at": available.isoformat(),
              "expires_at": expiry.isoformat(), "decision": "APPROVE",
              "setup": {"entry": 100, "stop": 99, "target": 102}}
    assert timely_discovery_approval(review, signal, available)
    assert not timely_discovery_approval(review, signal, requested)
    assert not timely_discovery_approval(review, signal, expiry)
    assert not timely_discovery_approval(dict(review, decision="WAIT"), signal, available)
    assert not timely_discovery_approval(dict(review, setup={**review["setup"], "target": 101}), signal, available)


def test_discovery_replay_waits_then_fills_or_rejects_deteriorated_quote():
    from datetime import timedelta
    from scripts.india_orb_compare import IST, Scenario, run
    from scripts.india_trade_shadow_replay import timely_discovery_approval
    from stockmarket.core.models import AssetClass, Instrument, Signal, SignalSide

    start = datetime(2026, 12, 11, 9, 45, tzinfo=IST)
    bar = start - timedelta(minutes=5)
    inst = Instrument("XNSE:TEST", "TEST", "NSE", "IN", AssetClass.EQUITY, "INR", "Asia/Kolkata", .05)
    signal = Signal(instrument_id=inst.instrument_id, symbol=inst.symbol, timestamp=bar,
                    strategy="orb_vwap", side=SignalSide.BUY, entry_price=100, stop_loss=99.6, take_profit=101)
    available = start + timedelta(minutes=1)
    expiry = start + timedelta(minutes=5)
    review = {"key": ["batch", inst.instrument_id, signal.strategy, "BUY", bar.isoformat()],
              "requested_at": start.isoformat(), "available_at": available.isoformat(),
              "expires_at": expiry.isoformat(), "decision": "APPROVE",
              "setup": {"entry": 100, "stop": 99.6, "target": 101}}
    observed = {start + timedelta(minutes=i): value for i, value in enumerate((100, 100, 100, 101))}
    session = {start.date(): {"picks": [(start, expiry, inst.instrument_id, "LONG")],
                              "until": start + timedelta(minutes=3), "forward_start": start,
                              "observation_minutes": set(observed)}}

    def replay():
        return run(Scenario("discovery"), {inst.instrument_id: inst}, session,
                   lambda _, iid, at: observed.get(at), lambda *args: (signal, {}),
                   candidate_gate=lambda iid, setup, at: timely_discovery_approval(review, setup, at),
                   revalidate_size=True)

    accepted = replay()
    assert accepted["entries"][0]["entry_at"] == (start + timedelta(minutes=2)).isoformat()
    assert accepted["executions"][0]["net"] > 0
    observed[start + timedelta(minutes=2)] = 100.65
    rejected = replay()
    assert rejected["entries"] == []
    assert rejected["rejections"]["fill economics"] == 1


def test_us_shadow_reuses_exchange_calendar_and_usd_costs():
    from datetime import date, time
    from scripts.india_trade_shadow_replay import shadow_market_session
    from stockmarket.core.us_paper_costs import US_PAPER_FRICTION_BPS, us_paper_fee

    day = shadow_market_session(date(2026, 12, 10), "US")
    early = shadow_market_session(date(2026, 11, 27), "US")
    assert day.timezone == "America/New_York"
    assert (day.market_open, day.entry_cutoff, day.square_off, day.market_close) == (
        time(9, 30), time(15, 30), time(15, 50), time(16))
    assert early.market_close == time(13)
    assert early.square_off == time(12, 50)
    assert US_PAPER_FRICTION_BPS == 5
    assert us_paper_fee(20, 100, False) == 0
    assert us_paper_fee(20, 100, True) == .05

