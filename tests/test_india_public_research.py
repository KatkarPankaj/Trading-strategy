import json
from datetime import datetime, timedelta, timezone

from scripts.india_public_research import parse_candidates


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
