"""Research the NSE session with public web search only. Produces advisory JSON."""

import argparse
import csv
from datetime import datetime
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--universe", type=Path, required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    args = parser.parse_args()
    with args.universe.open(encoding="utf-8-sig", newline="") as file:
        symbols = {row["Symbol"] for row in csv.DictReader(file) if row["Series"] == "EQ"}
    if len(symbols) != 50:
        raise SystemExit("Expected the reviewed 50-symbol NSE universe.")

    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    prompt = (
        f"Research the NSE cash market as of {now.isoformat()}. Search current public "
        "exchange filings, issuer releases and reliable financial news. Rank at most 25 "
        "of these Nifty 50 symbols for further intraday long research. Start with a fenced JSON "
        "object with a candidates array of objects: symbol, reasoning, confidence (low, "
        "medium or high evidence strength), and sources (array of objects with url and "
        "observed_at, an ISO 8601 timestamp with its original UTC offset). Consider today's "
        "financial news, earlier-session momentum, sector moves, filings, earnings and "
        "other catalysts. Earlier-session observations are discovery evidence. Explicitly "
        "describe when they occurred and never present them as current prices. Include "
        "only relevant, still-active catalysts. Keep each explanation under 35 words. "
        "Use sources actually returned by web search and put citations after the JSON block. "
        "Reject future reports and conflicting identities. Return an empty "
        "array when evidence is insufficient. The local strategy supplies entry, target "
        "and stop; do not provide them or invent indicators. Universe: "
        + ", ".join(sorted(symbols))
    )
    key = args.api_key_file.read_text(encoding="utf-8").strip()
    request = Request("https://api.openai.com/v1/responses", method="POST",
                      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                      data=json.dumps({"model": "gpt-4.1-mini", "tools": [{"type": "web_search"}],
                                       "tool_choice": "required", "input": prompt,
                                       "max_output_tokens": 6500,
                                       "include": ["web_search_call.action.sources"]}).encode())
    try:
        with urlopen(request, timeout=90) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise SystemExit(f"Public research request failed with HTTP {exc.code}.") from None
    except (URLError, TimeoutError, OSError):
        raise SystemExit("Public research request failed to reach OpenAI.") from None

    candidates = parse_candidates(result, symbols, now)
    print(json.dumps({"research_timestamp": now.isoformat(), "candidates": candidates},
                     ensure_ascii=True, indent=2))


def parse_candidates(result, symbols: set[str], now: datetime) -> list[dict]:
    output = [part for item in result.get("output", []) if item.get("type") == "message"
              for part in item.get("content", []) if part.get("type") == "output_text"]
    cited = {annotation["url"] for part in output for annotation in part.get("annotations", [])
             if annotation.get("type") == "url_citation"}
    cited.update(source["url"] for item in result.get("output", [])
                 if item.get("type") == "web_search_call"
                 for source in (item.get("action") or {}).get("sources", [])
                 if isinstance(source.get("url"), str))
    cited = {_source_identity(url) for url in cited}
    cited.discard(None)
    candidates = []
    seen = set()
    try:
        content = "".join(part["text"] for part in output).strip()
        if "```json" in content:
            content = content.split("```json", 1)[1].split("```", 1)[0].strip()
        raw = None
        partial = []
        for index, char in enumerate(content):
            if char != "{":
                continue
            try:
                document, _ = json.JSONDecoder().raw_decode(content[index:])
            except ValueError:
                continue
            if isinstance(document, dict) and "candidates" in document:
                raw = document["candidates"]
                break
            if isinstance(document, dict) and {"symbol", "reasoning", "sources"} <= document.keys():
                partial.append(document)
        if raw is None and partial:
            raw = partial
        if not isinstance(raw, list):
            raise ValueError("candidates must be a list")
    except (ValueError, KeyError, TypeError):
        raise SystemExit("Public research returned an invalid shortlist.") from None
    for row in raw:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        sources = []
        if not isinstance(row.get("sources"), list):
            continue
        for source in row["sources"]:
            if (not isinstance(source, dict) or not isinstance(source.get("url"), str)
                    or _source_identity(source["url"]) not in cited):
                continue
            try:
                observed_at = datetime.fromisoformat(source["observed_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if (observed_at.tzinfo is not None and observed_at <= now
                    and observed_at.astimezone(now.tzinfo).date() == now.date()):
                sources.append({"url": source["url"], "observed_at": observed_at.isoformat()})
        if (isinstance(symbol, str) and symbol in symbols and symbol not in seen and sources
                and isinstance(row.get("reasoning"), str) and row["reasoning"].strip()
                and row.get("confidence") in ("low", "medium", "high")):
            seen.add(symbol)
            candidates.append(dict(symbol=symbol, ranking=len(candidates) + 1,
                                   reasoning=row["reasoning"], confidence=row.get("confidence"),
                                   sources=sources, entry=None, target=None, stop_loss=None,
                                   status="LOCAL_VALIDATION_REQUIRED"))
            if len(candidates) == 25:
                break
    return candidates


def _source_identity(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if not key.lower().startswith("utm_")]
    return parts._replace(query=urlencode(query), fragment="").geturl()


if __name__ == "__main__":
    main()
