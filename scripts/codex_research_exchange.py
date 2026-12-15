"""Exchange advisory research files without connecting to the trading worker."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from stockmarket.core.ai.market_audit_learning import GUIDANCE, audit_learning_receipt


class ExchangeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Candidate(ExchangeModel):
    symbol: str = Field(pattern=r"^[A-Z0-9&-]{1,24}$")
    rank: int = Field(ge=1, le=25)
    strategy: str = Field(min_length=1)
    direction: Literal["LONG", "SHORT"]
    decision: Literal["APPROVE", "WAIT", "REJECT"]
    reasoning: str = Field(min_length=1)
    sources: list[str] = Field(min_length=1)
    evidence_at: AwareDatetime
    entry: FiniteFloat | None = Field(gt=0)
    target: FiniteFloat | None = Field(gt=0)
    stop: FiniteFloat | None = Field(gt=0)
    expected_net_inr: FiniteFloat | None


class AdvisoryBatch(ExchangeModel):
    snapshot_id: str
    evidence_cutoff: AwareDatetime
    expires_at: AwareDatetime
    candidates: list[Candidate] = Field(max_length=25)
    end_of_day_learning: list[str]

    @model_validator(mode="after")
    def check_candidates(self):
        if self.expires_at <= self.evidence_cutoff:
            raise ValueError("expiry must follow evidence cutoff")
        if len({c.symbol for c in self.candidates}) != len(self.candidates):
            raise ValueError("duplicate symbols")
        if [c.rank for c in self.candidates] != list(range(1, len(self.candidates) + 1)):
            raise ValueError("ranks must be consecutive and in order")
        for candidate in self.candidates:
            if candidate.evidence_at > self.evidence_cutoff:
                raise ValueError("candidate evidence is after the decision cutoff")
            entry, target, stop = candidate.entry, candidate.target, candidate.stop
            if entry is not None and target is not None and stop is not None:
                valid = stop < entry < target if candidate.direction == "LONG" else target < entry < stop
                if not valid:
                    raise ValueError("price bracket conflicts with direction")
        return self


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2, allow_nan=False)
        output.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("audit", type=Path)
    export.add_argument("output", type=Path)
    check = commands.add_parser("import")
    check.add_argument("packet", type=Path)
    check.add_argument("response", type=Path)
    check.add_argument("output", type=Path)
    commands.add_parser("schema")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    if args.command == "schema":
        print(json.dumps(AdvisoryBatch.model_json_schema(), indent=2))
    elif args.command == "export":
        from hashlib import sha256

        audit = read(args.audit)
        cutoff = datetime.fromisoformat(audit["cutoff"])
        receipt = audit_learning_receipt(cutoff, args.audit.parent)
        packet = {
            "evidence_cutoff": cutoff.isoformat(),
            "measurement": audit["measurement"],
            "learning_receipt": receipt,
            "guidance": [GUIDANCE[key] for key in receipt["ids"]] if receipt else [],
            "audit_status": audit["status"],
            "coverage": audit["real_market"]["coverage"],
            "scope": "Advisory only. Verify public sources. Leave unsupported levels and expected net null.",
        }
        packet["snapshot_id"] = sha256(json.dumps(packet, sort_keys=True).encode()).hexdigest()
        write(args.output, packet)
    else:
        packet = read(args.packet)
        batch = AdvisoryBatch.model_validate(read(args.response))
        if (batch.snapshot_id != packet["snapshot_id"]
                or batch.evidence_cutoff != datetime.fromisoformat(packet["evidence_cutoff"])):
            parser.error("response does not match the exported snapshot")
        write(args.output, {
            "authorization": "ADVISORY_ONLY",
            "received_at": now.isoformat(),
            "expired_on_receipt": now >= batch.expires_at,
            "source_measurement": packet["measurement"],
            "learning_receipt": packet["learning_receipt"],
            "batch": batch.model_dump(mode="json"),
        })


if __name__ == "__main__":
    main()
