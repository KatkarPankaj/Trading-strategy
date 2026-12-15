import json
from datetime import datetime, timezone

from scripts.initialize_historical_learning import run
from stockmarket.core.ai.historical_learning import saved_patterns


def test_quantitative_promotion_requires_real_price_provenance():
    from stockmarket.core.ai.historical_learning import has_validation_evidence

    spans = {"development": ("2026-01-01", "2026-01-31"),
             "validation": ("2026-02-01", "2026-02-28"),
             "test": ("2026-03-01", "2026-03-31")}
    evidence = {
        "point_in_time_membership": True, "point_in_time_features": True,
        "test_frozen_before_replay": True, "covered_sessions": list(range(30)),
        "source_references": ["reviewed-reference"],
        "folds": {name: {"start": dates[0], "end": dates[1], "sample": 25,
                         "expectancy": 1, "profit_factor": 1.2} for name, dates in spans.items()},
    }
    assert not has_validation_evidence(evidence)
    assert not has_validation_evidence(dict(evidence, price_evidence="SYNTHETIC_SOFTWARE_TEST_ONLY"))
    for source in ("REAL_MARKET_HISTORICAL", "REAL_MARKET_PAPER"):
        assert has_validation_evidence(dict(evidence, price_evidence=source))


def test_archived_pilot_reuses_completed_version_and_never_injects_shadow(tmp_path):
    source = tmp_path / "archive"
    source.mkdir()
    (source / "audit-2026-12-09-1015.json").write_text(json.dumps({
        "cutoff": "2026-12-09T10:15:00+05:30", "status": "COMPLETE",
        "real_market": {"coverage": {"200": 200}, "examples": {
            "INFY": {"replay": {"orb_vwap": {"trade": {
                "entry": "09:47", "exit": "10:01", "side": "LONG", "net": 25}}}}}},
    }), encoding="utf-8")
    root = tmp_path / "knowledge"
    market = root / "IN"
    market.mkdir(parents=True)
    first = run(source, market, "pilot")
    assert first["metrics"]["sample"] == 1
    assert run(source, market, "pilot") == first
    assert saved_patterns("IN", ["orb_vwap"], datetime.now(timezone.utc), root=root) == []
def test_public_history_is_market_scoped_and_point_in_time():
    from datetime import datetime
    from stockmarket.core.ai.historical_learning import saved_public_findings

    before = datetime.fromisoformat("2026-12-14T15:55:00+05:30")
    after = datetime.fromisoformat("2026-12-14T16:00:00+05:30")
    assert saved_public_findings("IN", before) == ([], None)
    india, version = saved_public_findings("IN", after)
    us, us_version = saved_public_findings("US", after)
    assert version == us_version and version.startswith("public-history-")
    assert len(india) == len(us) == 3
    assert all(row["id"].startswith("IN-") for row in india)
    assert all(row["id"].startswith("US-") for row in us)
