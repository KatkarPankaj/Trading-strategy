"""Capture two independent shortlists from one operator-reviewed public evidence file."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from stockmarket.core.ai.codex_shortlist import Citation, CodexShortlist, citation_rejection


def capture(market, symbols, strategies, evidence, as_of):
    if not evidence or any(citation_rejection(Citation.model_validate(
            {"url": row["url"], "observed_at": row["observed_at"]}), as_of) for row in evidence):
        raise ValueError("Frozen evidence must contain fresh, timestamped public HTTPS sources")
    arms = {}
    for arm, use_history in (("current_research", False), ("historical_context", True)):
        diagnostics = {}
        try:
            candidates = CodexShortlist(public_evidence=evidence, use_public_history=use_history)(
                symbols, as_of, market=market, strategies=strategies, diagnostics=diagnostics)
        except (RuntimeError, ValueError) as error:
            arms[arm] = {"status": "UNAVAILABLE", "reason": str(error), "diagnostics": diagnostics}
            continue
        arms[arm] = {"status": "COMPLETE", "candidates": candidates, "diagnostics": diagnostics}
    return {"market": market, "observed_at": as_of.isoformat(),
            "available_at": datetime.now(timezone.utc).isoformat(),
            "evidence_sha256": sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(),
            "public_evidence": evidence, "symbols": sorted(symbols), "strategies": strategies,
            "arms": arms}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=("IN", "US"))
    parser.add_argument("input", type=Path, help="Reviewed public-only JSON with symbols, strategies and evidence")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    request = json.loads(args.input.read_text(encoding="utf-8"))
    report = capture(args.market, set(request["symbols"]), request["strategies"],
                     request["evidence"], datetime.now(timezone.utc))
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
