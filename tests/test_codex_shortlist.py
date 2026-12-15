from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stockmarket.core.ai.codex_shortlist import CodexShortlist
from stockmarket.core.paper_worker import PaperWorkerLease


@pytest.mark.parametrize("market,symbol", [("IN", "INFY"), ("US", "MSFT")])
def test_subscription_shortlist_filters_evidence_and_bounds_dispatch(monkeypatch, tmp_path, market, symbol):
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.gettempdir", lambda: str(tmp_path))
    receipt = {"version": "paper-close-test", "ids": ["limited_evidence"]}
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.subscription_learning",
                        lambda *_: (["Evidence-backed fixture guidance"], receipt))
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.saved_patterns", lambda *_: [
        {"pattern_id": "reviewed-orb", "version": "fixture", "strategy": "orb_vwap",
         "direction": "LONG", "guidance": "Confirm entry economics."}])
    finding_id = market + "-public-example"
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.saved_public_findings", lambda *_: (
        [{"id": finding_id, "guidance": "Historical context fixture"}], "public-fixture"))
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    now -= timedelta(minutes=now.minute % 15)
    source = {"url": "https://example.com/announcement", "observed_at": now.isoformat()}
    candidate = {"symbol": symbol, "direction": "LONG", "confidence": "medium",
                 "strategy": "orb_vwap", "reasoning": "Dated public catalyst", "sources": [source],
                 "historical_pattern_ids": ["reviewed-orb", "fabricated"],
                 "historical_finding_ids": [finding_id, "invented"], "failure_conditions": ["Gap fades"]}
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert "CODEX_API_KEY" not in kwargs["env"]
        if args[1] == "login":
            return SimpleNamespace(returncode=0, stdout="", stderr="Logged in using ChatGPT")
        assert "--ignore-user-config" in args
        assert "Evidence-backed fixture guidance" in args[-1]
        assert "Historical context fixture" in args[-1]
        rows = [{**candidate, "sources": [
            {**source, "observed_at": (now + timedelta(minutes=1)).isoformat()}]},
            candidate, candidate, {**candidate, "symbol": "OUTSIDE"}]
        Path(args[args.index("--output-last-message") + 1]).write_text(
            json.dumps({"candidates": rows}), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("OPENAI_API_KEY", "ignored-test-key")
    monkeypatch.setenv("CODEX_API_KEY", "ignored-test-key")
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.subprocess.run", run)
    provider = CodexShortlist()
    report = {}
    rows = provider({symbol}, now, market=market, strategies=["orb_vwap"], diagnostics=report)
    assert [row["symbol"] for row in rows] == [symbol]
    assert rows[0]["historical_pattern_ids"] == ["reviewed-orb"]
    assert rows[0]["historical_finding_ids"] == [finding_id]
    assert rows[0]["ranking"] == 1
    assert datetime.fromisoformat(rows[0]["expires_at"]) == now + timedelta(minutes=15)
    sent = report.pop("learning_receipt")
    assert datetime.fromisoformat(sent.pop("sent_at")) >= now
    assert sent == receipt
    historical = report.pop("historical_learning_receipt")
    assert historical["status"] == "RESPONSE_RECEIVED"
    assert historical["public_knowledge_version"] == "public-fixture"
    assert historical["public_finding_ids"] == [finding_id]
    transport = report.pop("codex_transport")
    assert transport["request_bytes"] > transport["historical_context_bytes"] > 0
    assert transport["timeout_seconds"] == 120 and transport["exit_code"] == 0
    assert historical["patterns"] == [{"pattern_id": "reviewed-orb", "version": "fixture"}]
    assert report == {"raw_candidate_count": 4, "validated_candidate_count": 1,
                      "rejected_candidates": [
                          {"symbol": symbol, "reasons": ["CITATION_AFTER_CUTOFF"]},
                          {"symbol": symbol, "reasons": ["DUPLICATE_SYMBOL"]},
                          {"symbol": "OUTSIDE", "reasons": ["OUTSIDE_ELIGIBLE_UNIVERSE"]},
                      ]}
    with pytest.raises(RuntimeError, match="15 minutes"):
        provider({symbol}, now + timedelta(minutes=1), market=market, strategies=["orb_vwap"])
    assert len(calls) == 2


def test_shared_slot_blocks_other_market_without_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.gettempdir", lambda: str(tmp_path))
    lease = PaperWorkerLease(str(tmp_path / "stockmarket-codex-subscription"), machine_wide=True)
    try:
        provider = CodexShortlist()
        with pytest.raises(RuntimeError, match="CODEX_REQUEST_BUSY"):
            provider({"MSFT"}, datetime.now(timezone.utc), market="US", strategies=["orb_vwap"])
        assert provider.last_attempt == {}
    finally:
        lease.close()


def test_subscription_exec_timeout_is_distinct_from_unavailable_response(monkeypatch, tmp_path):
    from subprocess import TimeoutExpired

    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.subscription_learning", lambda *_: ([], None))

    def run(args, **kwargs):
        if args[1] == "login":
            return SimpleNamespace(returncode=0, stdout="", stderr="Logged in using ChatGPT")
        assert kwargs["timeout"] == 240
        raise TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.subprocess.run", run)
    report = {}
    with pytest.raises(RuntimeError, match="CODEX_EXEC_TIMEOUT after 240 seconds"):
        CodexShortlist(timeout_seconds=240)(
            {"AMD"}, datetime.now(timezone.utc), market="US", strategies=["orb_vwap"], diagnostics=report)
    assert report["codex_transport"]["failure"] == "EXEC_TIMEOUT"
    assert report["historical_learning_receipt"]["status"] == "DISPATCH_ATTEMPTED"


@pytest.mark.parametrize("market", ["IN", "US"])
def test_three_research_slots_accept_scheduler_jitter(monkeypatch, tmp_path, market):
    monkeypatch.setattr("stockmarket.core.ai.codex_shortlist.gettempdir", lambda: str(tmp_path))
    provider = CodexShortlist()
    calls = []
    monkeypatch.setattr(provider, "_research", lambda *args: calls.append(args) or [])
    base = datetime(2026, 12, 11, 16, tzinfo=timezone.utc)
    for seconds in (4, 900, 1800):
        provider(set(), base + timedelta(seconds=seconds), market=market, strategies=[])
    with pytest.raises(RuntimeError, match="15 minutes"):
        provider(set(), base + timedelta(seconds=1805), market=market, strategies=[])
    assert len(calls) == 3


def test_matched_comparison_sends_same_observations_to_independent_arms(monkeypatch):
    from scripts.compare_subscription_history import capture

    now = datetime.now(timezone.utc)
    evidence = [{"url": "https://example.com/news", "observed_at": now.isoformat(),
                 "observation": "Public catalyst"}]
    calls = []

    class FixtureProvider:
        def __init__(self, *, public_evidence, use_public_history):
            assert public_evidence == evidence
            self.history = use_public_history

        def __call__(self, symbols, as_of, *, market, strategies, diagnostics):
            assert (symbols, as_of, market, strategies) == ({"AMD"}, now, "US", ["orb_vwap"])
            calls.append(self.history)
            return [{"symbol": "AMD"}] if self.history else []

    monkeypatch.setattr("scripts.compare_subscription_history.CodexShortlist", FixtureProvider)
    report = capture("US", {"AMD"}, ["orb_vwap"], evidence, now)
    assert calls == [False, True]
    assert not report["arms"]["current_research"]["candidates"]
    assert report["arms"]["historical_context"]["candidates"] == [{"symbol": "AMD"}]
