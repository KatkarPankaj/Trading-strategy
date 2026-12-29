"""Bounded retrieval from separately initialized, versioned historical evidence."""

from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re


ROOT = Path("outputs/historical-paper-research")
PUBLIC_FINDINGS = Path(__file__).resolve().parents[4] / "config" / "public-historical-learning.json"
REAL_PRICE_EVIDENCE = frozenset({"REAL_MARKET_HISTORICAL", "REAL_MARKET_PAPER"})


def annual_learning(*, root=ROOT):
    """Read private annual-study receipts for local operator views."""
    directory = root / "IN" / "annual-intraday"
    try:
        version = json.loads((directory / "latest.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        version = "default"
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,48}", version):
        return {}, {}
    if version != "default":
        directory /= version
    receipts = []
    for filename in ("progress.json", "report.json"):
        try:
            receipt = json.loads((directory / filename).read_text(encoding="utf-8"))
            receipts.append(receipt if isinstance(receipt, dict) else {})
        except (OSError, ValueError):
            receipts.append({})
    return tuple(receipts)


def watch_study(*, root=ROOT):
    """Private opportunity replay, never a source of public recommendations."""
    try:
        report = json.loads((root / "IN" / "watch-study.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (isinstance(report, dict) and report.get("status") == "SHADOW_ONLY"
            and report.get("market") == "IN" and report.get("external_ai_permitted") is False
            and report.get("summary") and report.get("details")):
        return report
    return {}


def saved_public_findings(market, as_of, *, path=None):
    """Load the curated public subset of the completed study for the requested market."""
    try:
        content = (path or PUBLIC_FINDINGS).read_bytes()
        catalog = json.loads(content)
        if datetime.fromisoformat(catalog["available_at"]) > as_of:
            return [], None
        findings = [
            {key: row[key] for key in ("id", "date", "guidance", "source")}
            for row in catalog["findings"] if row["market"] == market
        ][:4]
        return findings, "public-history-" + sha256(content).hexdigest()[:16]
    except (OSError, ValueError, TypeError, KeyError):
        return [], None


def has_validation_evidence(item):
    """Require nonoverlapping chronological samples and positive unseen results."""
    folds = [item.get("folds", {}).get(name, {}) for name in ("development", "validation", "test")]
    try:
        dates = [tuple(datetime.fromisoformat(fold[key]) for key in ("start", "end")) for fold in folds]
        return (item.get("price_evidence") in REAL_PRICE_EVIDENCE
                and item.get("point_in_time_membership") is True
                and item.get("point_in_time_features") is True
                and item.get("test_frozen_before_replay") is True
                and len(set(item["covered_sessions"])) >= 30
                and all(start <= end for start, end in dates)
                and dates[0][1] < dates[1][0] and dates[1][1] < dates[2][0]
                and all(fold["sample"] >= 20 and fold["expectancy"] > 0
                        and fold["profit_factor"] > 1 for fold in folds[1:])
                and bool(item["source_references"]))
    except (KeyError, TypeError, ValueError):
        return False


def saved_patterns(market, strategies, as_of, *, root=ROOT):
    """Read reviewed public summaries only. Never launches a study or reads raw data."""
    market_root = root / market
    try:
        state = json.loads((market_root / "latest.json").read_text(encoding="utf-8"))
        report = json.loads((market_root / state["version"] / "report.json").read_text(encoding="utf-8"))
        if (report["market"] != market or report["status"] != "VALIDATED"
                or datetime.fromisoformat(report["available_at"]) > as_of):
            return []
        return [
            {key: item[key] for key in ("pattern_id", "strategy", "direction", "guidance", "version")}
            for item in report["patterns"]
            if item["validation_status"] == "VALIDATED" and item["external_ai_permitted"] is True
            and has_validation_evidence(item)
            and item["strategy"] in strategies and datetime.fromisoformat(item["expires_at"]) > as_of
        ][:4]
    except (OSError, ValueError, TypeError, KeyError):
        return []
