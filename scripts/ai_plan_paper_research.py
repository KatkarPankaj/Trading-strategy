"""Run and audit one public-only AI-led paper research round without submitting orders."""

import argparse
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from stockmarket.core.ai.codex_shortlist import CodexShortlist
from stockmarket.core.markets import SessionPhase, default_markets
from stockmarket.core.paper_worker import PaperWorkerLease
from stockmarket.core.persistence import open_store


def run(market, symbols, at, store, provider, validate=None):
    batch = f"{market}:{int(at.timestamp()) // 900}"
    if store.db.query("SELECT 1 FROM audit_log WHERE entity_type=? AND entity_id=?",
                      ("ai_paper_research", batch)):
        return {"batch": batch, "status": "ALREADY_RECORDED"}
    store.audit.append("ai-plan-research", "ROUND_STARTED", "ai_paper_research", batch,
                       {"market": market, "as_of": at.isoformat(), "provider": "codex_subscription"})
    details = {}
    try:
        candidates = provider(symbols, at, market=market, strategies=["ai_plan"], diagnostics=details)
    except (ValueError, RuntimeError) as exc:
        report = {"batch": batch, "status": "RESEARCH_UNAVAILABLE", "failure_type": type(exc).__name__}
    else:
        report = {"batch": batch, "status": "PLANS_RECORDED" if candidates else "NO_TRADE",
                  "candidate_count": len(candidates)}
        for plan in candidates:
            if validate is not None:
                plan["local_shadow"] = validate(plan)
            store.audit.append("ai-plan-research", "PLAN_RECORDED", "ai_paper_plan",
                               f"{batch}:{plan['symbol']}", plan)
        if validate is not None:
            report["recommendations"] = candidates
    store.audit.append("ai-plan-research", "ROUND_COMPLETED", "ai_paper_research", batch,
                       {**report, "research_diagnostics": details})
    return report


def india_shadow_validator(env, rows):
    from stockmarket.api.bootstrap import instrument_from_row
    from stockmarket.core.ai.relative_plan import relative_plan
    from stockmarket.core.data.provider import DataUnavailable, Quote
    from stockmarket.core.data.upstox import UpstoxProvider
    from stockmarket.core.india_charges import estimate_cnc_leg, paper_entry_economics
    from stockmarket.core.models import OrderSide
    from stockmarket.core.sizing import PaperCapitalAllocation, SizingLimits, size_position

    instruments = {row["symbol"]: instrument_from_row({
        "instrument_id": "XNSE:" + row["symbol"], "symbol": row["symbol"], "exchange": "XNSE",
        "market": "IN", "asset_class": "EQUITY", "currency": "INR", "timezone": "Asia/Kolkata",
        "tick_size": row["tick_size"], "lot_size": row["lot_size"], "trading_status": "ACTIVE",
        "payload": json.dumps(row),
    }) for row in rows}
    upstox = UpstoxProvider({item.instrument_id: item for item in instruments.values()},
                            Path(env["UPSTOX_ANALYTICS_TOKEN_FILE"]).read_text(encoding="utf-8-sig").strip(),
                            markets=default_markets())
    token = Path(env["API_TOKEN_FILE"]).read_text(encoding="utf-8-sig").strip()
    slippage_bps = float(env["MAX_SLIPPAGE_BPS"])
    allocation = PaperCapitalAllocation(100_000, 5_000, 3)
    limits = SizingLimits(
        risk_per_trade_pct=float(env["RISK_PER_TRADE_PCT"]), max_order_notional=allocation.per_trade,
        max_position_notional_pct=float(env["MAX_POSITION_NOTIONAL_PCT"]),
        max_sector_exposure_pct=float(env["MAX_SECTOR_EXPOSURE_PCT"]),
        max_total_notional=allocation.budget, allocation=allocation, equity_reserve_pct=.05,
    )

    def quote(instrument):
        request = Request("http://127.0.0.1:8007/market-data/upstox/status",
                          headers={"Authorization": f"Bearer {token}"})
        try:
            with urlopen(request, timeout=5) as response:
                feed = json.load(response)
            if feed["provider"] == "upstox" and feed["connected"]:
                for row in feed["quotes"]:
                    if row["instrument_id"] == instrument.instrument_id:
                        return Quote(instrument.instrument_id, row["price"],
                                     datetime.fromisoformat(row["timestamp"]), "upstox", row["bid"], row["ask"])
        except (URLError, ValueError, KeyError):
            pass
        raise DataUnavailable("Current Upstox stream quote unavailable")

    data = SimpleNamespace(get_quote=quote, get_ohlcv=upstox.get_ohlcv)
    clock = lambda: datetime.now(UTC)

    def validate(candidate):
        instrument = instruments[candidate["symbol"]]
        result = {"stock_name": instrument.name}
        plan, blocker = relative_plan(candidate, instrument, data, clock, slippage_bps=slippage_bps)
        if blocker:
            return {**result, "status": "WAIT" if blocker == "AI_WAIT" else "REJECTED", "reason": blocker}
        result["plan"] = plan.model_dump(mode="json")
        try:
            book = quote(instrument)
        except DataUnavailable:
            return {**result, "status": "REJECTED", "reason": "UPSTOX_EVIDENCE_UNAVAILABLE"}
        buy = candidate["direction"] == "LONG"
        slip = slippage_bps / 10_000
        now = clock()
        local = now.astimezone(ZoneInfo("Asia/Kolkata"))
        cutoff = datetime.combine(local.date(), time.fromisoformat(env["ENTRY_WINDOW_END"]), local.tzinfo)
        executable = (book.ask if buy else book.bid)
        if book.bid is None or book.ask is None or not 0 < book.bid <= book.ask:
            return {**result, "status": "REJECTED", "reason": "UPSTOX_BOOK_UNAVAILABLE_OR_STALE"}
        executable *= 1 + slip if buy else 1 - slip
        blocker = plan.entry_blocker(direction=candidate["direction"], now=now, cutoff=cutoff,
                                     quote_at=book.timestamp, last=book.price, executable=executable,
                                     quote_limit=timedelta(seconds=30))
        if blocker:
            return {**result, "status": "REJECTED", "reason": blocker}
        sized = size_position(instrument, OrderSide.BUY if buy else OrderSide.SELL,
                              entry_price=executable, stop_price=plan.stop, equity=100_000,
                              available_cash=allocation.budget, limits=limits)
        quantity = min(sized.quantity, int(env["MAX_POSITION_QUANTITY"]))
        quantity -= quantity % instrument.lot_size
        if quantity < instrument.minimum_order_quantity:
            return {**result, "status": "REJECTED", "reason": sized.reason or "SIZE_BELOW_MINIMUM"}
        half_spread = (book.ask - book.bid) / (book.ask + book.bid)
        exit_factor = 1 - half_spread if buy else 1 + half_spread
        economics = paper_entry_economics(
            quantity, executable, plan.target * exit_factor, plan.stop * exit_factor, buy=buy,
            slippage=slip, stop_stress_bps=float(env.get("INDIA_SYNTHETIC_PAPER_STOP_STRESS_BPS") or 40),
            fee_estimator=lambda qty, price, sell: estimate_cnc_leg(
                qty, price, sell=sell, delivery=False, conservative=False),
        )
        if economics["net_pnl"] <= 0:
            blocker = "NET_PROFIT_NON_POSITIVE"
        elif economics["stressed_net_reward_risk"] < 2:
            blocker = "STRESSED_REWARD_RISK_BELOW_2"
        elif economics["stressed_net_stop_loss"] > 2000:
            blocker = "STRESSED_LOSS_OVER_DAILY_BUDGET"
        return {**result, "status": "REJECTED" if blocker else "SHADOW_PASS", "reason": blocker,
                "quantity": quantity, "notional": executable * quantity, "economics": economics}

    return validate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=("IN", "US"))
    parser.add_argument("--codex-executable", default="codex")
    parser.add_argument("--research-assistant", action="store_true")
    args = parser.parse_args()
    if args.research_assistant and args.market != "IN":
        parser.error("--research-assistant is India-only")
    at = datetime.now(UTC)
    market = default_markets().get(args.market)
    exchange = "XNSE" if args.market == "IN" else "XNAS"
    local = at.astimezone(ZoneInfo(market.timezone))
    day = local.date()
    if market.phase(at, exchange) is not SessionPhase.REGULAR:
        print(json.dumps({"status": "MARKET_CLOSED", "market": args.market, "session": day.isoformat()}))
        return
    rows = json.loads(Path("config/instruments_india_upstox_nifty50.json").read_text()) if args.market == "IN" else []
    symbols = {row["symbol"] for row in rows} if rows else {"AAPL"}
    validate = None
    if args.research_assistant:
        from scripts.run_india_upstox_paper import environment
        validate = india_shadow_validator(environment(), rows)
    root = Path("outputs/ai-led-paper-research").resolve()
    root.mkdir(parents=True, exist_ok=True)
    suffix = "assistant-relative" if args.research_assistant else "research"
    ledger = root / f"{args.market.lower()}-{suffix}.db"
    lease = PaperWorkerLease(str(ledger), machine_wide=True)
    try:
        store = open_store(f"sqlite:///{ledger.as_posix()}")
        with closing(store.db):
            report = run(args.market, symbols, at, store, CodexShortlist(
                args.codex_executable, timeout_seconds=120 if args.research_assistant else 240,
                use_paper_learning=False, plan_mode=True, assistant_mode=args.research_assistant,
                shortable_symbols={row["symbol"] for row in rows if row.get("shortable") is True}
                if args.research_assistant else None), validate)
    finally:
        lease.close()
    print(json.dumps(report))


if __name__ == "__main__":
    main()
