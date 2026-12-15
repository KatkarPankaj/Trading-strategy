"""Allowlisted audit observations for advisory prompts."""

from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path


GUIDANCE = {
    "discovery_gap": "Check timestamped catalysts and unusual activity independently of prior shortlist membership.",
    "direction_mismatch": "Verify the direction against observations available at the decision time.",
    "late_shortlist": "Check when the move began and how much room remains after costs.",
    "execution_friction": "Check projected costs and confirm the entry remains inside the original bracket.",
    "limited_evidence": "Treat isolated observations as hypotheses and wait when corroboration is insufficient.",
    "loss_asymmetry": "Compare after-cost target profit with normal and stressed loss at the latest eligible quote. "
                      "Require evidence for the break-even win probability before suggesting changes.",
    "wait_expiry": "Specify a measurable confirmation for WAIT and reassess before expiry. Treat expired WAIT "
                   "decisions as unresolved observations when evaluating reviewer quality.",
}

PAPER_LEARNING_ROOTS = {
    "IN": Path("outputs/india-market-audit"),
    "US": Path("outputs/us-synthetic-parity-2026-12-02"),
}


def paper_close_learning(market: str, as_of: datetime) -> dict | None:
    """Read the newest usable synthetic close review for the requested market."""
    root = PAPER_LEARNING_ROOTS.get(market)
    if root is None:
        return None
    for path in sorted(root.glob("paper-close-learning-????-??-??.json"), reverse=True):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            ready = datetime.fromisoformat(report["available_at"])
            if (report["market"] == market and as_of - timedelta(days=7) <= ready <= as_of
                    and report["status"] == "COMPLETE"):
                return report
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def subscription_learning(market: str, as_of: datetime) -> tuple[list[str], dict | None]:
    report = paper_close_learning(market, as_of)
    if report is not None:
        ids = [key for key in GUIDANCE if key in report["guidance_ids"]]
        receipt = {"version": report["guidance_version"], "available_at": report["available_at"],
                   "session": report["session"], "ids": ids, "source": "SYNTHETIC_PAPER_CLOSE"}
    else:
        audit = audit_learning_receipt(as_of) if market == "IN" else None
        receipt = ({**audit, "version": "audit-" + audit["snapshot"], "source": "MARKET_AUDIT"}
                   if audit else None)
        ids = receipt["ids"] if receipt else []
    return [GUIDANCE[key] for key in ids], receipt


def audit_guidance(as_of: datetime, root: Path | None = None) -> list[str]:
    return [GUIDANCE[key] for key in audit_learning_ids(as_of, root)]


def audit_learning_ids(as_of: datetime, root: Path | None = None) -> list[str]:
    receipt = audit_learning_receipt(as_of, root)
    return receipt["ids"] if receipt else []


def audit_learning_receipt(as_of: datetime, root: Path | None = None) -> dict | None:
    root = root or Path(os.environ.get("INDIA_MARKET_AUDIT_DIR", "outputs/india-market-audit"))
    try:
        data = json.loads((root / "learning.json").read_text(encoding="utf-8"))
        ready = datetime.fromisoformat(data["available_at"])
        if not as_of - timedelta(days=7) <= ready <= as_of:
            return None
        ids = [key for key in GUIDANCE if key in data["validated_checks"]]
        fingerprint = sha256(json.dumps([ready.isoformat(), ids]).encode()).hexdigest()[:16]
        return {"ids": ids, "snapshot": fingerprint, "available_at": ready.isoformat()}
    except (OSError, ValueError, KeyError, TypeError):
        return None
