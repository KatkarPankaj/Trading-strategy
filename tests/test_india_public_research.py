import json
from datetime import datetime, timedelta, timezone
from collections import Counter
from io import StringIO

from scripts.india_public_research import parse_candidates
from stockmarket.core.ai import india_web_research


def test_earlier_session_evidence_is_retained_without_creating_trade_prices():
    now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    url = "https://example.org/issuer-release"
    early = {"url": url, "observed_at": (now - timedelta(hours=2)).isoformat()}
    future = {"url": url, "observed_at": (now + timedelta(minutes=1)).isoformat()}
    uncited = early | {"url": "https://example.org/uncited"}
    row = {"symbol": "TEST", "reasoning": "Earlier issuer disclosure",
           "confidence": "medium", "sources": [early, future, uncited]}
    body = json.dumps({"candidates": [row, row, row | {"symbol": "OTHER"}]})
    response = {"output": [{"type": "message", "content": [{
        "type": "output_text", "text": f"```json\n{body}\n```\nCitation notes",
        "annotations": [{"type": "url_citation", "url": url}],
    }]}]}

    candidate, = parse_candidates(response, {"TEST"}, now)

    assert candidate["sources"] == [early]
    assert candidate["ranking"] == 1
    assert candidate["entry"] is candidate["target"] is candidate["stop_loss"] is None


def test_recovers_complete_candidate_from_truncated_output_with_tool_source():
    now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    url = "https://example.org/news"
    row = {"symbol": "TEST", "reasoning": "Issuer release", "confidence": "medium",
           "sources": [{"url": url, "observed_at": now.isoformat()}]}
    response = {"output": [
        {"type": "web_search_call", "action": {"sources": [{"url": url + "?utm_source=openai"}]}},
        {"type": "message", "content": [{"type": "output_text",
         "text": '{"candidates": [' + json.dumps(row) + ', {"symbol":'}]},
    ]}
    candidate, = parse_candidates(response, {"TEST"}, now)
    assert candidate["symbol"] == "TEST"
    assert candidate["sources"] == row["sources"]


def test_capital_aware_research_sends_constraints_and_preserves_both_directions(monkeypatch):
    now = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)
    url = "https://example.org/session"
    source = {"url": url, "observed_at": now.isoformat()}
    row = {"reasoning": "Fixture liquidity and movement evidence", "confidence": "medium", "sources": [source]}
    candidates = [dict(row, symbol="BUY", direction="LONG"), dict(row, symbol="SELL", direction="SHORT"),
                  dict(row, symbol="MISSING")]
    response = {"output": [{"type": "message", "content": [{
        "type": "output_text", "text": json.dumps({"candidates": candidates}),
        "annotations": [{"type": "url_citation", "url": url}],
    }]}]}
    sent = {}

    def open_request(request, *, timeout):
        sent.update(json.loads(request.data))
        return StringIO(json.dumps(response))

    monkeypatch.setattr(india_web_research, "urlopen", open_request)
    ranked = india_web_research.research_candidates(
        {"BUY", "SELL", "MISSING"}, now, api_key="fixture", capital_context={
            "allocated_investment_capital_inr": 100000, "available_cash_inr": 95000,
            "maximum_investment_per_trade_inr": 5000, "desired_daily_profit_inr": None,
            "slippage_bps_per_leg": 20, "short_execution_enabled": False,
            "synthetic_strategy_lessons": {"evidence": "SYNTHETIC_PAPER_ONLY", "strategies": [
                {"strategy": "india_momentum", "closed_trades": 2, "expectancy_inr": -20},
            ]},
        })
    assert sent["tools"] == [{"type": "web_search"}]
    assert '"allocated_investment_capital_inr": 100000' in sent["input"]
    assert '"desired_daily_profit_inr": null' in sent["input"]
    assert "aspirational" in sent["input"]
    assert "SYNTHETIC_PAPER_ONLY" in sent["input"] and "india_momentum" in sent["input"]
    assert "Keep all synthetic outcomes out of real market evidence" in sent["input"]
    assert [(candidate["symbol"], candidate["direction"]) for candidate in ranked] == [
        ("BUY", "LONG"), ("SELL", "SHORT")]


def test_strict_india_research_requires_nonfuture_provider_time():
    now = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
    url = "https://example.org/issuer"
    timestamp = (now - timedelta(hours=1)).isoformat()
    source = {"url": url, "observed_at": timestamp}
    row = {"symbol": "TEST", "direction": "SHORT", "reasoning": "Issuer announcement",
           "confidence": "medium", "sources": [source]}
    provider_source = {"url": url}
    response = {"output": [
        {"type": "web_search_call", "action": {"sources": [provider_source]}},
        {"type": "message", "content": [{"type": "output_text",
                                        "text": json.dumps({"candidates": [row]})}]},
    ]}
    parse = lambda: india_web_research.parse_candidates(
        response, {"TEST"}, now, verify_evidence_time=True)
    assert parse() == []
    provider_source.update(observed_at=timestamp, published_at=(now + timedelta(hours=2)).isoformat())
    assert parse() == []
    provider_source["published_at"] = timestamp
    assert [item["symbol"] for item in parse()] == ["TEST"]
    source["evidence_kind"] = "published_catalyst"
    provider_source.clear()
    provider_source["url"] = url
    response["output"][1]["content"][0]["text"] = json.dumps({"candidates": [row]})
    assert india_web_research.parse_candidates(
        response, {"TEST"}, now, verify_evidence_time=True,
        publisher_timestamp=lambda _: datetime.fromisoformat(timestamp))


def test_article_structured_metadata_verifies_publication_but_not_quote():
    now = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
    published = (now - timedelta(minutes=5)).isoformat()
    parser = india_web_research._PublicationMetadata()
    parser.feed('<script type="application/ld+json">' + json.dumps({
        "@graph": [{"@type": "WebSite", "datePublished": now.isoformat()},
                   {"@type": "NewsArticle", "datePublished": published,
                    "dateModified": (now + timedelta(minutes=1)).isoformat()}],
    }) + "</script>")
    assert parser.timestamps == {datetime.fromisoformat(published)}
    assert parser.revisions == {now + timedelta(minutes=1)}
    url = "https://example.org/announcement"
    candidate = {"symbol": "TEST", "direction": "LONG", "confidence": "medium",
                 "reasoning": "Shares rose 3%", "sources": [{
                     "url": url, "observed_at": published, "evidence_kind": "published_catalyst",
                 }]}
    result = {"output": [
        {"type": "web_search_call", "action": {"sources": [{"url": url}]}},
        {"type": "message", "content": [{"type": "output_text",
                                         "text": json.dumps({"candidates": [candidate]})}]},
    ]}
    diagnostics = Counter()
    assert not india_web_research.parse_candidates(
        result, {"TEST"}, now, verify_evidence_time=True, diagnostics=diagnostics,
        publisher_timestamp=lambda _: datetime.fromisoformat(published))
    assert diagnostics["provider_source_missing_timestamp_pair"] == 1
    assert diagnostics["quantitative_claim_without_market_timestamp"] == 1
