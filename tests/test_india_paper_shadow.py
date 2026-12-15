import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from stockmarket.core.ai.schemas import ResearchNoteSchema
from stockmarket.core.india_paper_shadow import IndiaPaperShadow, paper_session_facts


def test_session_review_realized_pnl_uses_only_completed_trade_outcomes():
    def query(sql, bounds):
        if "FROM fills" in sql:
            return [{"fills": 5}]
        if "FROM paper_outcomes" in sql:
            return [{"payload": json.dumps({"currency": "INR", "net_pnl": net, "fees": fees})}
                    for net, fees in [(25.713, 25.23), (9.926, 6.89)]]
        if "CANDIDATE_FAILED" in sql:
            return [{"n": 0}]
        return []

    store = SimpleNamespace(db=SimpleNamespace(read_snapshot=nullcontext, query=query))
    facts = paper_session_facts(store, "2026-12-07")
    assert facts["fills"] == 5
    assert facts["completed_trades"] == 2
    assert facts["realized_net_inr"] == 35.64
    assert facts["charges_inr"] == 32.12


def test_prior_learning_reconciles_legacy_session_facts():
    legacy = {
        "source": "SYNTHETIC_SOFTWARE_TEST_ONLY",
        "session": "2026-12-07",
        "learning_version": "ledger-grounded-v1",
        "ledger_facts": {"realized_net_inr": 25.48},
        "learning": {"supporting_points": ["Incorrect ledger P&L", "Keep the review observation"]},
    }
    audit = SimpleNamespace(latest=lambda _: {"action": "INDIA_SHADOW_SUMMARY", "payload": json.dumps(legacy)})
    shadow = IndiaPaperShadow(
        audit=audit, provider=None, instruments={}, analyst=None, slippage_bps=20, clock=None,
        session_facts=lambda day: {"realized_net_inr": 35.64, "completed_trades": 2, "fills": 5},
    )
    points = shadow.prior_learning()["learning"]["supporting_points"]
    assert "35.64 realized net" in points[0]
    assert points[1] == "Keep the review observation"


def test_india_shadow_samples_restarts_and_reviews_once_without_execution():
    start = datetime(2026, 12, 2, 4, tzinfo=timezone.utc)
    moment = [start]
    price = [100.0]
    events = []
    calls = []

    def append(_, action, __, entity, payload=None, **___):
        events.append({"action": action, "entity": entity, "payload": json.dumps(payload or {})})

    def analyze(task, payload, **kwargs):
        calls.append((task, json.loads(payload)))
        note = ResearchNoteSchema(title="99 trades", thesis="99 trades.",
                                  supporting_points=["99 profitable trades", "REVIEW_SAMPLING"])
        return SimpleNamespace(ok=True, output=note)

    audit = SimpleNamespace(append=append,
                            entries=lambda entity: [row for row in events if row["entity"] == entity],
                            latest=lambda actions: next((row for row in reversed(events)
                                                         if row["action"] in actions), None))
    provider = SimpleNamespace(get_quote=lambda _: SimpleNamespace(
        price=price[0], timestamp=moment[0]))
    instruments = {symbol: SimpleNamespace(instrument_id=symbol)
                   for symbol in ("XNSE:RANKED", "XNSE:UNSELECTED")}

    def create():
        return IndiaPaperShadow(audit=audit, provider=provider, instruments=instruments,
                                analyst=SimpleNamespace(analyze=analyze),
                                clock=lambda: moment[0], slippage_bps=20,
                                session_facts=lambda _: {
                                    "completed_trades": 0, "fills": 0, "realized_net_inr": 0,
                                    "strategy_holds": 2, "research_rejections": 1,
                                    "candidate_processing_errors": 1})

    shadow = create()
    close = start + timedelta(minutes=20)
    progress = {"rankings": {"XNSE:RANKED": {"rank": 1}},
                "decisions": {"XNSE:RANKED": {"status": "REJECTED", "reason": "WEAK_VOLUME"}}}
    shadow.observe(moment[0], regular=True, close_at=close, progress=progress)
    moment[0] += timedelta(minutes=1)
    shadow.observe(moment[0], regular=True, close_at=close, progress=progress)
    assert len(events) == 1
    shadow = create()
    moment[0] = start + timedelta(minutes=5)
    shadow.observe(moment[0], regular=True, close_at=close, progress=progress)
    moment[0] += timedelta(minutes=5)
    price[0] = 102
    shadow.observe(moment[0], regular=True, close_at=close, progress={})
    moment[0] = close
    shadow.observe(moment[0], regular=False, close_at=close, progress={})
    assert len(calls) == 1 and calls[0][0] == "research_note"
    assert shadow.summary["counts"]["targets"] == 2
    assert shadow.summary["rows"][0]["initial"]["decision"]["reason"] == "WEAK_VOLUME"
    assert shadow.summary["rows"][1]["initial"]["decision"]["status"] == "NOT_SHORTLISTED"
    assert shadow.summary["rows"][0]["hypothetical_net_pnl"] > 0
    assert "99 trades" not in json.dumps(shadow.summary)
    assert "0 completed trades" in shadow.summary["learning"]["supporting_points"][0]
    restarted = create()
    restarted.observe(moment[0], regular=False, close_at=close, progress={})
    assert len(calls) == 1 and restarted.prior_learning()["source"] == "SYNTHETIC_SOFTWARE_TEST_ONLY"
