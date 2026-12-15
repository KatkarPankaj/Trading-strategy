"""Research the NSE session with public web search only. Produces advisory JSON."""

from collections import Counter
from datetime import datetime, timedelta
import json
from html.parser import HTMLParser
import re
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from .http_errors import provider_error
from .market_audit_learning import GUIDANCE, audit_guidance


WEB_RESEARCH_MODEL = "gpt-4.1-mini"
_PUBLICATION_HOSTS = {
    "www.nseindia.com", "nsearchives.nseindia.com", "www.bseindia.com",
    "www.thehindubusinessline.com", "www.reuters.com", "hdfcsky.com",
    "www.ndtvprofit.com", "upstox.com",
}


class _PublicationMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.timestamps = set()
        self.revisions = set()
        self._article_json = None

    def _add_timestamp(self, value, target):
        if not isinstance(value, str):
            return
        try:
            at = datetime.fromisoformat(value)
        except ValueError:
            return
        if at.tzinfo is not None:
            target.add(at)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self._article_json = []
        if tag != "meta":
            return
        field = attrs.get("property") or attrs.get("name") or attrs.get("itemprop")
        if field not in {"article:published_time", "datePublished", "article:modified_time", "dateModified"}:
            return
        target = self.revisions if field in {"article:modified_time", "dateModified"} else self.timestamps
        self._add_timestamp(attrs.get("content"), target)

    def handle_data(self, data):
        if self._article_json is not None:
            self._article_json.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self._article_json is None:
            return
        data, self._article_json = self._article_json, None
        try:
            document = json.loads("".join(data))
        except ValueError:
            return
        nodes = document if isinstance(document, list) else [document]
        for node in nodes:
            if isinstance(node, dict):
                self._article_timestamps(node)
                graph = node.get("@graph")
                if isinstance(graph, list):
                    for item in graph:
                        if isinstance(item, dict):
                            self._article_timestamps(item)

    def _article_timestamps(self, item):
        types = item.get("@type")
        types = [types] if isinstance(types, str) else types
        if not isinstance(types, list) or not set(
                value for value in types if isinstance(value, str)
        ).intersection({"Article", "NewsArticle", "ReportageNewsArticle"}):
            return
        self._add_timestamp(item.get("datePublished"), self.timestamps)
        self._add_timestamp(item.get("dateModified"), self.revisions)


class _NoPublisherRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _publisher_timestamp(url: str, as_of: datetime) -> datetime | None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in _PUBLICATION_HOSTS:
        return None
    try:
        with build_opener(_NoPublisherRedirect).open(url, timeout=2) as response:
            if response.headers.get_content_type() != "text/html":
                return None
            parser = _PublicationMetadata()
            parser.feed(response.read(256_000).decode("utf-8", errors="replace"))
    except (URLError, OSError, ValueError):
        return None
    if len(parser.timestamps) != 1 or any(at > as_of for at in parser.timestamps | parser.revisions):
        return None
    return next(iter(parser.timestamps))


def research_candidates(
    symbols: set[str], now: datetime, *, api_key: str,
    capital_context: Mapping[str, object] | None = None,
    verify_evidence_time: bool = False,
    opportunity_audit: bool = False,
    diagnostics: Counter | None = None,
    validated_guidance: list[str] | None = None,
) -> list[dict]:
    """Rank the supplied Nifty 50 symbols using OpenAI Responses web search."""
    if not symbols:
        return []
    direction_rules = (
        "Rank both directions when evidence warrants, without quotas. "
        "Short ideas are research-only where the configured strategy disallows short sales. "
        if capital_context is not None else "Rank candidates for long research only. "
    )
    prompt = (
        f"Research the NSE cash market as of {now.isoformat()}. Search current public "
        "exchange filings, issuer releases and reliable financial news. Rank at most 25 "
        "of these supplied NSE symbols for further intraday research. Start with a fenced JSON "
        "object with a candidates array of objects: symbol, direction (LONG or SHORT), reasoning, confidence (low, "
        "medium or high evidence strength), market_conditions (uptrend, downtrend, range_bound, or uncertain), "
        "and sources (array of objects with url and "
        "observed_at, an ISO 8601 timestamp with its original UTC offset). Consider today's "
        "financial news, recent historical stock performance, liquidity, volatility, likely intraday "
        "price movement, market and sector trends, "
        "filings, earnings and other catalysts. Earlier observations are discovery evidence. Explicitly "
        "describe when they occurred and never present them as current prices. Include "
        "only relevant evidence and still-active catalysts with sources from today or the prior "
        "seven days. Keep each explanation under 35 words. "
        "Use sources actually returned by web search and put citations after the JSON block. "
        "Reject future reports and conflicting identities. Return an empty "
        "array when evidence is insufficient. The local strategy supplies entry, target "
        "and stop, and selects among momentum, pullback, range reversion and breakout setups. "
        "Market conditions are research observations only. Rank opportunities without requiring an entry signal. "
        f"Do not invent indicators. {direction_rules}"
        "Use available cash and maximum investment per trade to estimate feasible notional without leverage. "
        "Prioritize evidence-backed movement with meaningful potential net profit after both legs' charges "
        "and slippage. Explain what supports remaining upside or downside from the latest verified "
        "observation. Distinguish movement already made from movement still plausible before the close, "
        "and account for nearby support or resistance when verified. State when remaining room is uncertain. "
        "Treat the desired daily profit as aspirational. If it is null, no objective was set. "
        "Never increase leverage, relax risk constraints, or recommend trades merely to meet an objective. "
        "Do not prescribe order size, entry, target or stop.\n"
        "Treat strategy-specific lessons and recent outcomes marked synthetic as simulator feedback only. "
        "Use them to check cost sensitivity and repeated exit patterns. Small samples cannot rank strategies. "
        "Keep all synthetic outcomes out of real market evidence and source citations. "
        "For intraday price claims use a verified timestamp for the underlying market observation, "
        "which is different from a page retrieval time. Label each source evidence_kind as market_observation "
        "for a price claim or published_catalyst for an issuer or news event. For a catalyst, use the publisher's "
        "explicit publication time as observed_at. Avoid full-session figures before the session ends.\n"
        f"Account and cost context (INR): {json.dumps({k: v for k, v in (capital_context or {}).items() if k != 'audit_learning_receipt'}, sort_keys=True)}\n"
        "Universe: " + ", ".join(sorted(symbols))
    )
    if opportunity_audit:
        prompt += ("\nRank this research-only Nifty 200 watchlist for the next assessment interval. "
                   "Favor independently timestamped issuer statements, filings and reported catalysts. "
                   "Copy exact HTTPS URLs from the returned citations into each source record. "
                   "Use raw article URLs, with no Markdown or guessed paths. "
                   "A publication time is never a price observation. If verified price evidence is absent, "
                   "omit all price and percentage claims. An empty list is valid.")
    if validated_guidance is None:
        ids = (capital_context or {}).get("audit_learning_ids")
        validated_guidance = ([GUIDANCE[key] for key in GUIDANCE if key in ids]
                              if isinstance(ids, list) else audit_guidance(now))
    if guidance := validated_guidance:
        prompt += "\nAdvisory process checks: " + " ".join(guidance)
    request = Request("https://api.openai.com/v1/responses", method="POST",
                      headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                      data=json.dumps({"model": WEB_RESEARCH_MODEL, "tools": [{"type": "web_search"}],
                                       "tool_choice": "required", "input": prompt,
                                       "max_output_tokens": 6500,
                                       "include": ["web_search_call.action.sources"]}).encode())
    try:
        with urlopen(request, timeout=90) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"Public research request failed with {provider_error(exc)}.") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("Public research request failed to reach OpenAI.") from None

    candidates = parse_candidates(result, symbols, now, source_lookback_days=0 if opportunity_audit else 7,
                                  require_direction=capital_context is not None,
                                  verify_evidence_time=verify_evidence_time,
                                  diagnostics=diagnostics,
                                  publisher_timestamp=(lambda url: _publisher_timestamp(url, now))
                                  if verify_evidence_time else None)
    return candidates if capital_context is not None else [row for row in candidates if row["direction"] == "LONG"]


def parse_candidates(result, symbols: set[str], now: datetime, *,
                     source_lookback_days: int = 0, require_direction: bool = False,
                     verify_evidence_time: bool = False,
                     publisher_timestamp: Callable[[str], datetime | None] | None = None,
                     diagnostics: Counter | None = None) -> list[dict]:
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
    verified_times = {}
    counts = diagnostics if diagnostics is not None else Counter()
    if verify_evidence_time:
        for item in result.get("output", []):
            if item.get("type") != "web_search_call":
                continue
            for source in (item.get("action") or {}).get("sources", []):
                counts["provider_sources"] += 1
                if not isinstance(source, dict):
                    counts["provider_source_missing_timestamp_pair"] += 1
                    continue
                try:
                    published = datetime.fromisoformat(source["published_at"])
                    observed = datetime.fromisoformat(source["observed_at"])
                except (KeyError, TypeError, ValueError):
                    counts["provider_source_missing_timestamp_pair"] += 1
                    continue
                if (published.tzinfo is not None and observed.tzinfo is not None
                        and observed <= published <= now and isinstance(source.get("url"), str)):
                    verified_times.setdefault(_source_identity(source["url"]), set()).add(observed)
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
        raise ValueError("Public research returned an invalid shortlist.") from None
    publisher_cache = {}
    counts["returned_candidates"] = len(raw)
    for row in raw:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        direction = row.get("direction") if require_direction else row.get("direction", "LONG")
        sources = []
        unverified = False
        verified_market_observation = False
        if not isinstance(row.get("sources"), list):
            continue
        for source in row["sources"]:
            if not isinstance(source, dict) or not isinstance(source.get("url"), str):
                counts["source_record_missing_url"] += 1
                unverified = True
                continue
            if _source_identity(source["url"]) not in cited:
                counts["uncited_source"] += 1
                unverified = True
                continue
            try:
                observed_at = datetime.fromisoformat(source["observed_at"])
            except (KeyError, TypeError, ValueError):
                counts["invalid_observation_timestamp"] += 1
                unverified = True
                continue
            earliest_date = now.date() - timedelta(days=source_lookback_days)
            identity = _source_identity(source["url"])
            verified = observed_at in verified_times.get(identity, ())
            verified_market_observation |= verified and source.get("evidence_kind") == "market_observation"
            if (verify_evidence_time and not verified and publisher_timestamp is not None
                    and source.get("evidence_kind") == "published_catalyst"
                    and observed_at.tzinfo is not None and observed_at <= now):
                if identity not in publisher_cache and len(publisher_cache) < 8:
                    publisher_cache[identity] = publisher_timestamp(identity)
                verified = publisher_cache.get(identity) == observed_at
                if not verified:
                    counts["publisher_timestamp_unverified"] += 1
            if (observed_at.tzinfo is not None and observed_at <= now
                    and observed_at.astimezone(now.tzinfo).date() >= earliest_date
                    and (not verify_evidence_time or verified)):
                sources.append({"url": source["url"], "observed_at": observed_at.isoformat()})
            else:
                unverified = True
                counts["evidence_time_rejected"] += 1
        reasoning = row.get("reasoning")
        if (verify_evidence_time and isinstance(reasoning, str)
                and re.search(r"\d\s*(?:%|percent\b)|(?:₹|\bINR\s*)\s*\d", reasoning, re.I)
                and not verified_market_observation):
            unverified = True
            counts["quantitative_claim_without_market_timestamp"] += 1
        if (isinstance(symbol, str) and symbol in symbols and symbol not in seen and sources
                and (not verify_evidence_time or not unverified)
                and direction in ("LONG", "SHORT")
                and isinstance(reasoning, str) and reasoning.strip()
                and row.get("confidence") in ("low", "medium", "high")):
            seen.add(symbol)
            candidates.append(dict(symbol=symbol, direction=direction, ranking=len(candidates) + 1,
                                   reasoning=reasoning, confidence=row.get("confidence"),
                                   market_conditions=(row.get("market_conditions") if
                                       row.get("market_conditions") in ("uptrend", "downtrend", "range_bound")
                                       else "uncertain"),
                                   sources=sources, entry=None, target=None, stop_loss=None,
                                   status="LOCAL_VALIDATION_REQUIRED"))
            if len(candidates) == 25:
                break
    counts["validated_candidates"] = len(candidates)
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
