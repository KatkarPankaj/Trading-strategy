"""Manually initialize shadow historical learning from existing local audit evidence."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from scripts.deploy_india_evidence_when_flat import write_report
from stockmarket.core.ai.historical_learning import ROOT, has_validation_evidence
from stockmarket.core.ai.market_audit_learning import GUIDANCE
from stockmarket.core.paper_worker import PaperWorkerLease


def metrics(rows):
    by_exit = defaultdict(float)
    for row in rows:
        by_exit[row["session"], row["exit"]] += row["net"]
    balance = peak = drawdown = 0
    for _, change in sorted(by_exit.items()):
        balance += change
        peak = max(peak, balance)
        drawdown = max(drawdown, peak - balance)
    wins = [row["net"] for row in rows if row["net"] > 0]
    losses = [-row["net"] for row in rows if row["net"] < 0]
    return {
        "sample": len(rows), "wins": len(wins), "losses": len(losses),
        "net": round(sum(row["net"] for row in rows), 2),
        "expectancy": round(sum(row["net"] for row in rows) / len(rows), 2) if rows else None,
        "profit_factor": round(sum(wins) / sum(losses), 3) if losses else None,
        "payoff_ratio": round(sum(wins) / len(wins) / (sum(losses) / len(losses)), 3)
        if wins and losses else None,
        "closed_sample_drawdown": round(drawdown, 2),
    }


def consume(path):
    archive = json.loads(path.read_text(encoding="utf-8"))
    day = date.fromisoformat(archive["cutoff"][:10]).isoformat()
    market = archive.get("real_market") or {}
    rows = []
    for symbol, example in market.get("examples", {}).items():
        for strategy, evaluation in example.get("replay", {}).items():
            trade = evaluation.get("trade") or {}
            net = trade.get("net")
            if not isinstance(net, (int, float)) or not isfinite(net):
                continue
            rows.append({"session": day, "symbol": symbol, "strategy": strategy,
                         "direction": trade["side"], "entry": trade["entry"], "exit": trade["exit"],
                         "net": net, "sector": example.get("sector"),
                         "stop_or_target": trade.get("result"), "source": path.name})
    coverage = market.get("coverage") or {}
    if isinstance(coverage, dict):
        coverage = coverage.get("200", 0)
    return {"session": day, "status": archive["status"], "coverage": coverage, "rows": rows}


def run(archive_dir, market_root, version):
    run_dir = market_root / version
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        paths = sorted(archive_dir.glob("audit-????-??-??-????.json"))
        if not paths:
            raise ValueError("No archived India market audit windows found")
        manifest = [{"path": str(p.resolve()), "sha256": sha256(p.read_bytes()).hexdigest()} for p in paths]
        write_report(manifest_path, manifest)
    report_path = run_dir / "report.json"
    if report_path.exists():
        return json.loads(report_path.read_text(encoding="utf-8"))
    status_path = run_dir / "progress.json"
    write_report(status_path, {"status": "IN_PROGRESS", "windows": len(manifest)})
    for i, item in enumerate(manifest):
        checkpoint = run_dir / f"window-{i:04}.json"
        if checkpoint.exists():
            continue
        path = Path(item["path"])
        if sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError(f"Frozen source changed: {path.name}. Use a new explicit version.")
        write_report(checkpoint, consume(path))
    windows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(run_dir.glob("window-*.json"))]
    unique = {}
    for window in windows:
        for row in window["rows"]:
            key = tuple(row[name] for name in ("session", "symbol", "strategy", "direction", "entry", "exit"))
            unique.setdefault(key, row)
    groups = defaultdict(list)
    for row in unique.values():
        groups[row["strategy"], row["direction"]].append(row)
    now = datetime.now(timezone.utc)
    report = {
        "version": version, "market": "IN", "status": "SHADOW_ONLY", "available_at": now.isoformat(),
        "sessions": sorted({row["session"] for row in windows}),
        "sessions_with_complete_window": sorted({row["session"] for row in windows if row["coverage"] == 200
                                                 and row["status"] == "COMPLETE"}),
        "window_status": dict(Counter(row["status"] for row in windows)),
        "metrics": metrics(list(unique.values())),
        "patterns": [
            {"pattern_id": f"IN:{strategy}:{direction}", "version": version, "market": "IN",
             "strategy": strategy, "direction": direction, "sector": "multiple", "regime": "unstratified",
             "validation_status": "SHADOW_ONLY", "external_ai_permitted": False, "confidence": "unvalidated",
             "failure_conditions": ["No point-in-time index membership or untouched test cohort"],
             "source_references": sorted({item["source"] for item in rows}),
             "session_count": len({item["session"] for item in rows}), "metrics": metrics(rows),
             "expires_at": (now + timedelta(days=30)).isoformat()}
            for (strategy, direction), rows in sorted(groups.items())
        ],
        "limitations": [
            "Archived retrospective first-trade samples from overlapping audit windows.",
            "Drawdown is a chronological sum of independent closed samples, not portfolio drawdown.",
            "No survivorship-safe membership or point-in-time news and corporate-action panel.",
            "Thirty-session study and untouched testing remain pending verified licensed inputs.",
            "No raw historical data was fetched, retained or sent to a model by this command.",
        ],
    }
    write_report(report_path, report)
    write_report(status_path, {"status": "COMPLETE_SHADOW_PILOT", "processed_windows": len(windows)})
    write_report(market_root / "latest-shadow.json", {"version": version})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Reuse to resume; choose a new version to repeat")
    parser.add_argument("--archive", type=Path, default=Path("outputs/india-market-audit"))
    parser.add_argument("--market", choices=("IN", "US"), default="IN")
    evidence = parser.add_mutually_exclusive_group()
    evidence.add_argument("--reviewed-report", type=Path, help="Import separately reviewed historical fold evidence")
    evidence.add_argument("--downgrade", help="Pattern ID to suspend in a new version")
    parser.add_argument("--evidence-ref", help="Supporting evidence for a downgrade")
    args = parser.parse_args()
    if not args.version.isascii() or not args.version.replace("-", "").isalnum():
        parser.error("version must use ASCII letters, digits, or hyphens")
    if args.market != "IN" and not (args.reviewed_report or args.downgrade):
        parser.error("US needs separate, reviewed point-in-time evidence")
    market_root = ROOT / args.market
    market_root.mkdir(parents=True, exist_ok=True)
    lease = PaperWorkerLease(str(market_root / "initialization"), machine_wide=True)
    try:
        if args.reviewed_report or args.downgrade:
            report = update_reviewed(args, market_root)
        else:
            report = run(args.archive, market_root, args.version)
    finally:
        lease.close()
    print(json.dumps({k: report[k] for k in (
        "status", "sessions", "sessions_with_complete_window", "window_status", "metrics") if k in report}))


def update_reviewed(args, market_root):
    destination = market_root / args.version
    if destination.exists():
        raise ValueError("Use a new explicit version to preserve review history")
    if args.reviewed_report:
        evidence = json.loads(args.reviewed_report.read_text(encoding="utf-8"))
        if evidence["market"] != args.market or not evidence["patterns"]:
            raise ValueError("Reviewed evidence is empty or belongs to another market")
        patterns = []
        for item in evidence["patterns"]:
            if not has_validation_evidence(item):
                raise ValueError(f"Pattern lacks chronological validation: {item['pattern_id']}")
            datetime.fromisoformat(item["expires_at"])
            patterns.append({**item, "version": args.version, "validation_status": "VALIDATED",
                             "guidance": GUIDANCE[item["guidance_id"]]})
    else:
        if not args.evidence_ref:
            raise ValueError("Downgrade requires supporting evidence")
        previous = json.loads((market_root / "latest.json").read_text(encoding="utf-8"))["version"]
        patterns = json.loads((market_root / previous / "report.json").read_text(encoding="utf-8"))["patterns"]
        matches = [item for item in patterns if item["pattern_id"] == args.downgrade]
        if len(matches) != 1:
            raise ValueError("No unique matching pattern in the active version")
        matches[0].update(validation_status="DOWNGRADED", downgrade_evidence=args.evidence_ref)
    report = {"version": args.version, "market": args.market, "patterns": patterns,
              "status": "VALIDATED" if any(p["validation_status"] == "VALIDATED" for p in patterns)
              else "SHADOW_ONLY", "available_at": datetime.now(timezone.utc).isoformat()}
    destination.mkdir()
    write_report(destination / "report.json", report)
    write_report(market_root / "latest.json", {"version": args.version})
    return report


if __name__ == "__main__":
    main()
