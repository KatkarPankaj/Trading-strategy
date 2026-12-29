"""Benchmark installed Ollama models using fictional market evidence only."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from time import monotonic

from stockmarket.core.ai.local_decision import OllamaDecisionAgent
from stockmarket.core.india_charges import estimate_cnc_leg


def benchmark(model, repetitions, *, cpu_only=False, scenario="mixed"):
    agent = OllamaDecisionAgent(model, cpu_only=cpu_only)
    results = []
    for _ in range(repetitions):
        now = datetime.now(timezone.utc)
        expiry = now + timedelta(minutes=5)
        observations = {}
        for symbol, prices, thesis in [
            ("FIXTUREA", [98, 99, 100, 101], (
                "Fictional earnings beat; the confirmed breakout held above 100. Recent session "
                "high and resistance is 104.00; observed pullbacks held 100.20. Relative volume is 2.4."
                if scenario == "clear_breakout" else "Fictional earnings beat and rising volume"
            )),
            ("FIXTUREB", [99, 99, 99, 99], "Flat, no catalyst"),
            ("FIXTUREC", [100, 99, 98, 97], "Fictional downgrade and falling price"),
            ("FIXTURED", [98, 100, 98, 100], "Fictional rumor without confirmation"),
        ]:
            bars = [{"at": (now - timedelta(minutes=5 * (4 - i))).isoformat(),
                     "open": p - 0.1, "high": p + 0.2, "low": p - 0.2, "close": p,
                     "volume": 1000 + 250 * i} for i, p in enumerate(prices)]
            last = prices[-1]
            observations[symbol] = {
                "last": last, "bid": last - 0.05, "ask": last + 0.05, "tick_size": 0.05,
                "bars": bars, "recent_close_change_pct": 100 * (last / prices[0] - 1),
                "relative_volume_to_recent_bars": 1.4, "public_lead": {"reasoning": thesis},
            }
        started = monotonic()
        try:
            response = agent({"as_of": now.isoformat(), "expiry_ceiling": expiry.isoformat(),
                              "observations": observations})
        except (RuntimeError, ValueError) as exc:
            results.append({"seconds": round(monotonic() - started, 2),
                            "error": str(exc) if isinstance(exc, RuntimeError) else "INVALID_SCHEMA"})
            continue
        outcomes = []
        seen = set()
        for pick in response.candidates:
            plan = pick.plan
            item = observations.get(pick.symbol)
            if (not item or pick.symbol in seen or not plan.bracket_valid("LONG")
                    or not now < plan.expires_at <= expiry):
                outcomes.append([pick.symbol, "INVALID_SYMBOL_BRACKET_OR_EXPIRY"])
                continue
            seen.add(pick.symbol)
            # Fixture-only costs and quantity. The running worker still owns all sizing and risk controls.
            blocker, _ = plan.after_cost_entry(
                direction="LONG", bid=item["bid"], ask=item["ask"], quantity=40,
                slippage=0.002, stop_stress_bps=20, minimum_net_reward_risk=0.50,
                loss_budget=100, short_allowed=False,
                fee_estimator=lambda qty, price, sell: estimate_cnc_leg(
                    qty, price, sell=sell, delivery=False, conservative=False),
                now=now, cutoff=expiry, quote_at=now, last=item["last"],
                quote_limit=timedelta(seconds=30), close=item["last"], close_at=now - timedelta(minutes=5),
            )
            outcomes.append([pick.symbol, blocker or "FIXTURE_ECONOMICS_PASS"])
        results.append({"seconds": round(monotonic() - started, 2), "schema_valid": True,
                        "outcomes": outcomes, "no_trade": not response.candidates})
    return {"model": model, "cpu_only": cpu_only, "scenario": scenario, "runs": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="+")
    parser.add_argument("--repetitions", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--cpu-only", action="store_true")
    parser.add_argument("--scenario", choices=("mixed", "clear_breakout"), default="mixed")
    args = parser.parse_args()
    for tag in args.models:
        print(json.dumps(benchmark(tag, args.repetitions, cpu_only=args.cpu_only,
                                   scenario=args.scenario)), flush=True)
