"""Research the NSE session with public web search only. Produces advisory JSON."""

import argparse
import csv
from datetime import datetime
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockmarket.core.ai.india_web_research import parse_candidates, research_candidates  # noqa: E402,F401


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
    key = args.api_key_file.read_text(encoding="utf-8").strip()
    try:
        candidates = research_candidates(symbols, now, api_key=key)
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    print(json.dumps({"research_timestamp": now.isoformat(), "candidates": candidates},
                     ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
