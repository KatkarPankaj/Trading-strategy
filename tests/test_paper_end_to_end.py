"""Deterministic research-to-paper-trading integration test.

The production composition (`build_context`) and HTTP API are exercised end to end with an
injected clock, a controlled research-only market-data fixture and a test-only advisory AI.
No network access, paid API or broker credential is used, and nothing leaves the paper broker.
"""

from __future__ import annotations

import json
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import pandas as pd

from stockmarket.api.app import create_app
from stockmarket.api.bootstrap import build_context
from stockmarket.core.ai import AIAnalyst
from stockmarket.core.data.provider import Quote
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.data.provider import DataUnavailable
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass
from stockmarket.core.persistence import SQLiteDatabase, Store, migrate
from stockmarket.core.recovery import rebuild_portfolio
from stockmarket.core.settings import ConfigurationError, load_settings
from stockmarket.core.strategies import OrbVwapStrategy
from stockmarket.core.strategies.orb_vwap import OrbVwapConfig

from test_personal_research import AS_OF, AdvisoryAI, ResearchData


TOKEN = "end-to-end-test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
STARTING_CASH = 100_000.0
ENV = {
    "APP_ENV": "test", "MARKETS": "US", "BASE_CURRENCY": "USD",
    "API_TOKEN": TOKEN, "DATA_PROVIDER": "mock", "PERSONAL_RESEARCH": "false",
    "INSTRUMENT_BOOTSTRAP": "none", "PAPER_STARTING_CASH": str(STARTING_CASH),
    "ENTRY_WINDOW_START": "09:45", "ENTRY_WINDOW_END": "15:00",
    "MAX_POSITION_QUANTITY": "100", "MAX_ORDER_NOTIONAL": "25000",
    "RESEARCH_SESSIONS": json.dumps({"US": {
        "opening_range_minutes": 15, "entry_cutoff": "15:00",
        "square_off": "15:55", "late_entry_start": "12:00"}}),
}


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class ControlledData(ResearchData):
    """Research fixture whose quote price and timestamp are set explicitly by the test."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.price = 102.0
        self.quote_at: datetime | None = None

    def get_quote(self, instrument):
        quote = super().get_quote(instrument)
        return Quote(quote.instrument_id, self.price, self.quote_at or self.clock(), self.name)


def market_stats(_instrument_id):
    return {
        "correlated_exposure": 0.0,
        "average_daily_traded_value": 100_000_000.0,
        "expected_slippage_bps": 5.0,
    }


def make_store() -> Store:
    db = SQLiteDatabase()
    migrate(db)
    return Store(db)


class PaperEndToEndTests(unittest.TestCase):
    def test_existing_account_task_preserves_universe_and_restores_entry_pause(self):
        root = Path(__file__).resolve().parents[1]
        tasks = json.loads((root / ".vscode" / "tasks.json").read_text(encoding="utf-8"))
        task = next(item for item in tasks["tasks"]
                    if item["label"] == "Start existing US paper account (no universe import)")
        options = task["options"]["env"]
        self.assertIn("$env:INSTRUMENT_MASTER_FILE='';", task["command"])
        self.assertIn("$env:INSTRUMENT_BOOTSTRAP='none';", task["command"])
        self.assertIn("$env:ENABLE_LIVE_TRADING='false';", task["command"])
        self.assertEqual(options["AUTO_MIGRATE"], "false")
        self.assertEqual(options["MAX_TRADES_PER_DAY"], "2")
        self.assertEqual(json.loads(options["CANDIDATE_RESEARCH_SETTINGS"])["news_max_items"], 5)
        self.store.audit.append(
            "fixture", "PAPER_LOOP_ENTRIES_PAUSED", "paper-loop", "automatic-entries",
            {"reason": "capacity review", "at": self.clock(), "exits_remain_enabled": True})
        ctx = self.context(auto_loop=True, extra_env={
            "AUTO_MIGRATE": "false", "MAX_TRADES_PER_DAY": options["MAX_TRADES_PER_DAY"],
            "INSTRUMENT_MASTER_FILE": "", "INSTRUMENT_BOOTSTRAP": "none",
        })
        self.assertEqual(set(ctx.instruments), {self.instrument_id})
        self.assertEqual(ctx.settings.risk.max_trades_per_day,
                         int(options["MAX_TRADES_PER_DAY"]))
        self.assertEqual(ctx.settings.risk.max_open_positions, 5)
        self.assertFalse(ctx.paper_loop.status()["operator_entries_enabled"])
        monitor = ctx.paper_loop.protective_monitor
        monitor.enable()
        monitor.run_once()
        self.assertTrue(monitor.enabled)
        self.assertEqual(monitor.status()["state"], "HEALTHY")
        self.assertFalse(ctx.paper_loop.status()["operator_entries_enabled"])
        self.assertEqual(self.store.orders.all(), [])
        self.assertEqual(ctx.mode, "PAPER")
        self.assertIsNone(ctx.live)

    def test_full_universe_is_the_default_with_optional_explicit_research_ceiling(self):
        ctx = self.context(auto_loop=True, extra_env={"PAPER_AUTO_LOOP_TOP_N": ""})
        self.assertIsNone(ctx.autonomous_research.settings.max_candidates)
        self.assertIsNone(ctx.autonomous_paper_trading.max_candidates)
        self.assertEqual(ctx.paper_loop.settings.top_n, 25)
        capped = self.context(auto_loop=True, extra_env={
            "PAPER_AUTO_LOOP_TOP_N": "25",
            "AUTONOMOUS_RESEARCH_SETTINGS": '{"max_candidates":25}',
        })
        self.assertEqual(capped.autonomous_research.settings.max_candidates, 25)
        self.assertEqual(capped.autonomous_paper_trading.max_candidates, 25)
        self.assertEqual(capped.paper_loop.settings.top_n, 25)

    def test_expanded_us_master_and_fifty_trade_policy_use_existing_paper_composition(self):
        root = Path(__file__).resolve().parents[1]
        tasks = json.loads((root / ".vscode" / "tasks.json").read_text(encoding="utf-8"))
        task = next(item for item in tasks["tasks"]
                    if item["label"] == "Start US Paper Auto-Loop API")
        ctx = self.context(auto_loop=True, extra_env={
            "PAPER_AUTO_LOOP_TOP_N": "",
            "INSTRUMENT_MASTER_FILE": str(root / "config" / "instruments_us_paper.json"),
            "MAX_TRADES_PER_DAY": task["options"]["env"]["MAX_TRADES_PER_DAY"],
        })
        self.assertEqual(len(ctx.instruments), 30)
        self.assertEqual(ctx.settings.risk.max_trades_per_day,
                         int(task["options"]["env"]["MAX_TRADES_PER_DAY"]))
        self.assertEqual(ctx.settings.risk.max_open_positions, 5)
        self.assertIsNone(ctx.autonomous_research.settings.max_candidates)
        self.assertIsNone(ctx.autonomous_paper_trading.max_candidates)
        self.assertEqual(ctx.paper_loop.settings.top_n, 25)
        self.assertIsNone(ctx.live)
        self.assertEqual(ctx.mode, "PAPER")

    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.db.close)
        instrument = default_markets().get("US").instrument(
            "AAPL", mic="XNAS", asset_class=AssetClass.EQUITY, tick_size=0.01)
        self.instrument_id = instrument.instrument_id
        self.store.instruments.save(instrument)
        self.clock = Clock(AS_OF)
        self.data = ControlledData(self.clock)
        self.ai = AdvisoryAI()

    def context(self, *, auto_loop=False, allow_short=False, token_budget=None,
                experimental_selection=True, extra_env=None):
        env = dict(ENV, PAPER_AUTO_LOOP=str(auto_loop).lower(), PAPER_AUTO_LOOP_TOP_N="1")
        env.update(extra_env or {})
        ctx = build_context(
            load_settings(env), env, store=self.store,
            market_stats=market_stats, sector_of=lambda _: "TECHNOLOGY",
            research_analyst=AIAnalyst(self.ai, clock=self.clock, token_budget=token_budget),
            research_strategies={"orb_vwap": OrbVwapStrategy(OrbVwapConfig(allow_short=allow_short))},
            clock=self.clock, market_data_provider=self.data,
        )
        self.addCleanup(ctx.market_data.close)
        if experimental_selection:
            # Existing lifecycle fixtures exercise exploratory execution, not validation certification.
            research_run = ctx.autonomous_research.run

            def experimental_run(*args, **kwargs):
                kwargs["validated_selection"] = False
                return research_run(*args, **kwargs)

            ctx.autonomous_research.run = experimental_run
        return ctx

    def test_automatic_selection_without_approved_policy_is_persisted_and_never_orders(self):
        ctx = self.context(auto_loop=True, experimental_selection=False)
        result = ctx.paper_loop.tick()
        cycle = ctx.autonomous_paper_trading.get_run(result["run_id"])
        candidate = cycle["candidates"][0]
        self.assertEqual(candidate["status"], "RESEARCH_REJECTED")
        assessment = candidate["payload"]["research_assessment"]
        self.assertEqual(assessment["status"], "NO_VALIDATED_STRATEGY")
        self.assertIn("orb_vwap=NOT_A_QUALIFIED_LAB_VERSION", assessment["error"])
        self.assertIsNone(assessment["recommended_strategy"])
        self.assertEqual(len(self.ai.users), 1)
        self.assertEqual(self.store.orders.all(), [])
        self.assertEqual(self.store.fills.all(), [])
        self.assertEqual(self.store.signals.recent(), [])
        self.assertEqual(self.store.prospective.decisions()[0]["selected_strategy"], "NO_TRADE")
        research = ctx.autonomous_research.get_run(
            cycle["payload"]["research_run_id"])
        self.assertEqual(research["selection_scope"], "VALIDATED_AUTOMATIC")
        restarted = self.context(auto_loop=True, experimental_selection=False)
        self.assertEqual(restarted.paper_loop.tick()["run_id"], result["run_id"])
        self.assertEqual(self.store.orders.all(), [])

    def test_diagnostics_show_validation_block_and_restart_adds_no_cycle(self):
        ctx = self.context(auto_loop=True, experimental_selection=False)
        first = ctx.paper_loop.tick()
        restarted = self.context(auto_loop=True, experimental_selection=False)
        self.assertEqual(restarted.paper_loop.tick()["run_id"], first["run_id"])
        report = self.client(restarted).get("/paper/diagnostics", headers=HEADERS).json()
        cycle = report["last_cycle"]
        self.assertEqual((report["market"], report["trading_mode"]), ("US", "PAPER"))
        self.assertEqual(report["automatic_entries"], "BLOCKED_NO_VALIDATED_STRATEGY")
        self.assertEqual(cycle["run_id"], first["run_id"])
        self.assertEqual(cycle["strategy_eligibility"], "BLOCKED_NO_VALIDATED_STRATEGY")
        self.assertEqual(cycle["primary_rejection_reason"], "NO_VALIDATED_STRATEGY")
        self.assertEqual(cycle["data_freshness"]["status"], "NOT_EVALUATED_NO_STRATEGY_SIGNAL")
        self.assertEqual((cycle["orders_submitted"], cycle["orders_with_fills"]), (0, 0))
        self.assertEqual(report["ledger"], {"orders": 0, "fills": 0})
        self.assertEqual(len(self.store.autonomous_paper_cycles.recent(10)), 1)

    def test_diagnostics_show_complete_cycle_paper_fill(self):
        # Test-only exploratory selection: demonstrates the order path, not validation approval.
        ctx = self.context(auto_loop=True)
        tick = ctx.paper_loop.tick()
        self.assertEqual((tick["action"], tick.get("status")), ("CYCLE", "COMPLETE"), tick)
        report = self.client(ctx).get("/paper/diagnostics", headers=HEADERS).json()
        cycle = report["last_cycle"]
        self.assertEqual(cycle["strategy_eligibility"], "STRATEGY_SELECTED")
        self.assertIsNone(cycle["primary_rejection_reason"])
        self.assertEqual((cycle["orders_submitted"], cycle["orders_with_fills"]), (1, 1))
        self.assertEqual(report["ledger"], {"orders": 1, "fills": 1})
        self.assertEqual(cycle["data_freshness"]["status"], "EVALUATED")
        self.assertGreaterEqual(cycle["data_freshness"]["age_seconds"], 0)
        self.assertEqual(report["scheduler"]["last_tick_action"], "CYCLE")

    def test_diagnostics_show_strategy_abstention(self):
        self.data.intraday = ResearchData(breakout=False).intraday
        self.data.price = 100.0
        ctx = self.context(auto_loop=True)
        ctx.paper_loop.tick()
        cycle = self.client(ctx).get("/paper/diagnostics", headers=HEADERS).json()["last_cycle"]
        self.assertEqual(cycle["primary_rejection_reason"], "NO_CONFIRMED_BREAKOUT")
        self.assertEqual(cycle["orders_submitted"], 0)
        self.assertEqual(self.store.orders.all(), [])

    def test_adaptive_discovery_rotates_but_validation_gate_still_blocks_entries(self):
        discovery = {"PAPER_DISCOVERY_ENABLED": "true", "PAPER_DISCOVERY_HOLD_MINUTES": "30"}
        ctx = self.context(auto_loop=True, experimental_selection=False, extra_env=discovery)
        self.assertEqual(ctx.paper_loop.settings.interval_minutes, 15)
        ticks = []
        for minutes in (0, 15, 30):
            self.clock.at = AS_OF + timedelta(minutes=minutes)
            ticks.append(ctx.paper_loop.tick())
        cycle = ctx.autonomous_paper_trading.get_run(ticks[-1]["run_id"])
        plan = cycle["payload"]["discovery"]
        self.assertEqual(plan["deprioritized"], [self.instrument_id])
        rotated = next(item for item in plan["decisions"] if item["action"] == "ROTATED")
        self.assertEqual((rotated["reason_code"], rotated["hold_code"]),
                         ("HOLD_THRESHOLD_EXCEEDED", "HOLD_NO_VALIDATED_STRATEGY"))
        for candidate in cycle["candidates"]:
            self.assertEqual(candidate["payload"]["research_assessment"]["status"],
                             "NO_VALIDATED_STRATEGY")
        self.assertEqual(len(self.ai.users), 1)
        self.assertEqual(self.store.orders.all(), [])
        self.assertEqual(self.store.fills.all(), [])

    def test_exploratory_paper_mode_trades_through_gates_and_is_labelled(self):
        ctx = self.context(auto_loop=True, experimental_selection=False,
                           extra_env={"PAPER_EXPLORATORY_AUTO_ENTRIES": "true"})
        tick = ctx.paper_loop.tick()
        self.assertEqual((tick["action"], tick.get("status")), ("CYCLE", "COMPLETE"), tick)
        cycle = ctx.autonomous_paper_trading.get_run(tick["run_id"])
        self.assertEqual(cycle["payload"]["selection_scope"], "EXPLORATORY_UNVALIDATED")
        trace = cycle["candidates"][0]["payload"]["decision_trace"]
        self.assertEqual((trace["final_status"], trace["selection_scope"]),
                         ("FILLED", "EXPLORATORY_UNVALIDATED"))
        final_gate = trace["gate_outcomes"][-1]
        self.assertEqual(final_gate["risk_decision"]["status"], "APPROVED")
        orders = self.store.orders.all()
        self.assertEqual([(o["status"], o["trade_intent"]) for o in orders], [("FILLED", "BUY")])
        research = ctx.autonomous_research.get_run(cycle["payload"]["research_run_id"])
        self.assertEqual(research["selection_scope"], "EXPERIMENTAL_RESEARCH")
        report = self.client(ctx).get("/paper/diagnostics", headers=HEADERS).json()
        self.assertEqual(report["selection_mode"], "EXPLORATORY_UNVALIDATED")
        self.assertEqual(report["last_cycle"]["selection_scope"], "EXPLORATORY_UNVALIDATED")
        self.assertIn("not validation evidence", report["detail"])
        # Exploratory fills never make the strategy validated.
        self.assertEqual(ctx.candidate_assessment.automatic_qualification(
            "orb_vwap", self.instrument_id), "NOT_A_QUALIFIED_LAB_VERSION")

    def test_exploratory_switch_rejects_invalid_values(self):
        with self.assertRaises(ConfigurationError):
            self.context(auto_loop=True, extra_env={"PAPER_EXPLORATORY_AUTO_ENTRIES": "maybe"})

    def test_india_experimental_candidate_fills_and_books_net_stop_loss(self):
        self._india_experimental_candidate_exit("STOP_LOSS", 100.0)

    def test_india_experimental_candidate_fills_and_books_net_target(self):
        self._india_experimental_candidate_exit("TAKE_PROFIT", 104.0)

    def test_us_progressive_synthetic_session_books_stop_and_grounded_learning(self):
        self._us_progressive_synthetic_session("STOP_LOSS", 100.0)

    def test_us_synthetic_history_respects_the_existing_calendar_and_tick_grid(self):
        market = default_markets().get("US")
        instrument = market.instrument("AAPL", mic="XNAS", asset_class=AssetClass.EQUITY, tick_size=0.01)
        close = datetime(2026, 11, 27, 18, tzinfo=timezone.utc)
        feed = MockProvider({instrument.instrument_id: instrument}, synthetic_us=True, clock=lambda: close)
        history = feed.get_ohlcv(instrument, "1d", close - timedelta(days=120), close)
        self.assertGreater(len(history), 45)
        intraday = feed.get_ohlcv(instrument, "5m", close - timedelta(days=1), close)
        self.assertEqual(len(intraday), 42)
        self.assertLess(intraday.index.max(), close)
        for column in ("open", "high", "low", "close"):
            self.assertTrue(intraday[column].map(instrument.is_valid_price).all())

    def test_us_progressive_synthetic_session_books_target_and_grounded_learning(self):
        self._us_progressive_synthetic_session("TAKE_PROFIT", 104.0)

    def _us_progressive_synthetic_session(self, exit_reason, exit_price):
        fixture = self.data
        instrument = default_markets().get("US").instrument(
            "AAPL", mic="XNAS", asset_class=AssetClass.EQUITY, tick_size=0.01)

        class SessionFeed(MockProvider):
            def get_ohlcv(self, current, interval, start, end):
                return fixture.get_ohlcv(current, interval, start, end)

            def get_quote(self, current):
                return Quote(current.instrument_id, fixture.price, self._clock(), self.name)

        self.data = SessionFeed({instrument.instrument_id: instrument},
                                synthetic_us=True, clock=self.clock)
        base_complete = self.ai.complete

        def complete(system, user):
            if '"shadow_counts"' in user and '"ledger_facts"' in user:
                return json.dumps({"title": "Synthetic review", "thesis": "Review sample cadence.",
                                   "supporting_points": ["REVIEW_SAMPLING"]})
            return base_complete(system, user)

        self.ai.complete = complete
        ctx = self.context(auto_loop=True, experimental_selection=False, extra_env={
            "US_SYNTHETIC_PAPER": "true", "PAPER_EXPLORATORY_AUTO_ENTRIES": "true",
        })
        loop = ctx.paper_loop
        monitor = loop.protective_monitor
        entry_at = self.clock.at
        session_open = entry_at.replace(hour=13, minute=30)
        close = session_open + timedelta(minutes=390)
        self.clock.at = session_open
        monitor.enable()
        self.assertEqual(monitor.run_once()["status"], "HEALTHY")
        with patch.object(loop, "tick", side_effect=loop._stop.set):
            loop._run()
        loop._stop.clear()
        fixture.price = 101.99
        while self.clock.at < entry_at:
            monitor.run_once()
            loop.tick()
            self.clock.at += timedelta(minutes=1)
        self.assertEqual(self.store.orders.all(), [])
        tick = loop.tick()
        self.assertEqual(tick["action"], "CYCLE", tick)
        self.assertEqual(loop.status()["progressive_research"]["assessed"], [self.instrument_id])
        self.assertEqual(self.store.fills.all(), [])
        fixture.price = 102.0
        self.clock.at += timedelta(seconds=1)
        monitor.run_once()
        self.assertEqual([fill["side"] for fill in self.store.fills.all()], ["BUY"])
        fixture.price = exit_price
        self.clock.at += timedelta(seconds=1)
        monitor.run_once()
        fills = self.store.fills.all()
        self.assertEqual([fill["side"] for fill in fills], ["BUY", "SELL"])
        from stockmarket.core.us_paper_costs import us_paper_fee

        self.assertEqual(fills[0]["fee"], 0)
        self.assertEqual(fills[1]["fee"], us_paper_fee(fills[1]["quantity"], fills[1]["price"], True))
        self.assertGreater(fills[1]["fee"], 0)
        self.assertTrue(all(fill["slippage"] > 0 for fill in fills))
        self.clock.at = entry_at + timedelta(minutes=1)
        while self.clock.at < close:
            monitor.run_once()
            loop.tick()
            self.clock.at += timedelta(minutes=1)
        self.assertEqual(loop.tick()["action"], "MARKET_CLOSED")
        summary = loop.status()["shadow_learning"]["summary"]
        self.assertEqual(summary["ledger_facts"]["completed_trades"], 1)
        outcome, = self.client(ctx).get("/paper/outcomes", headers=HEADERS).json()["outcomes"]
        self.assertIn(exit_reason, outcome["exit_reasons"])
        gross = (fills[1]["price"] - fills[0]["price"]) * fills[0]["quantity"]
        self.assertAlmostEqual(outcome["net_pnl"], gross - sum(fill["fee"] for fill in fills))
        self.assertEqual(summary["ledger_facts"]["realized_net_usd"], round(outcome["net_pnl"], 2))
        self.assertEqual(summary["learning_status"], "COMPLETE")
        self.assertEqual(summary["counts"]["observed"], 1)

    def test_india_web_watch_reevaluates_new_bar_and_submits_only_one_buy(self):
        self._india_experimental_candidate_exit("TAKE_PROFIT", 104.0, wait_for_breakout=True)

    def test_india_synthetic_short_proposal_fills_and_covers_at_net_profit(self):
        self._india_experimental_candidate_exit("TAKE_PROFIT", 96.5, short_entry=True)

    def test_india_synthetic_short_is_covered_by_protective_stop(self):
        self._india_experimental_candidate_exit("STOP_LOSS", 98.6, short_entry=True)

    def test_india_multi_strategy_prefers_better_after_cost_setup_over_first_qualifier(self):
        self._india_experimental_candidate_exit("TAKE_PROFIT", 96.5, short_entry=True, multi=True)

    def _india_experimental_candidate_exit(self, exit_reason, exit_price, *, wait_for_breakout=False,
                                           short_entry=False, multi=False):
        self.store = make_store()
        self.addCleanup(self.store.db.close)
        instrument = default_markets().get("IN").instrument(
            "SUNPHARMA", mic="XNSE", asset_class=AssetClass.EQUITY, tick_size=0.05)
        self.store.instruments.save(instrument)
        session_open = datetime(2026, 12, 2, 3, 45, tzinfo=timezone.utc)
        entry_at = session_open + timedelta(minutes=150)
        session_close = session_open + timedelta(minutes=375)
        self.clock.at = session_open
        self.data.daily.index = (
            pd.bdate_range(end="2026-12-01", periods=len(self.data.daily), tz="Asia/Kolkata")
            + pd.Timedelta(hours=15, minutes=30)
        )
        self.data.intraday.index = pd.date_range(
            "2026-12-02 09:15", periods=len(self.data.intraday), freq="5min", tz="Asia/Kolkata")
        if wait_for_breakout:
            self.data.intraday.iloc[-2] = [100.0, 100.2, 99.8, 100.0, 1000.0]
            self.data.intraday.iloc[-1] = [102.0, 102.2, 101.8, 102.0, 10000.0]
        if short_entry:
            self.data.intraday.iloc[-2] = [98.0, 98.2, 97.8, 98.0, 10000.0]
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        symbols = ["SUNPHARMA"] + [f"FIXTURE{i:02d}" for i in range(49)]
        constituents = path / "index.csv"
        constituents.write_text("Company Name,Industry,Symbol,Series\n" + "".join(
            f"{symbol},Healthcare,{symbol},EQ\n" for symbol in symbols), encoding="utf-8")
        master = path / "master.csv"
        master.write_text(
            "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
            "tick_size,lot_size,instrument_type,segment,exchange\n" + "".join(
                f"{257 + index * 256},{index + 1},{symbol},{symbol},0,,0,0.05,1,EQ,NSE,NSE\n"
                for index, symbol in enumerate(symbols)), encoding="utf-8")
        bars = self.data

        class SessionFeed(MockProvider):
            def get_ohlcv(self, current, interval, start, end):
                if current.instrument_id != instrument.instrument_id:
                    raise DataUnavailable("No bars for this synthetic fixture candidate")
                return bars.get_ohlcv(current, interval, start, end)

            def get_quote(self, current):
                if current.instrument_id == instrument.instrument_id:
                    return Quote(current.instrument_id, bars.price, bars.clock(), self.name)
                return super().get_quote(current)

        self.data = SessionFeed({instrument.instrument_id: instrument},
                                clock=self.clock, synthetic_india=True)
        base_complete = self.ai.complete

        def complete(system, user):
            if '"shadow_counts"' in user and '"ledger_facts"' in user:
                return json.dumps({"title": "Fixture review", "thesis": "Synthetic only.",
                                   "supporting_points": ["REVIEW_SAMPLING"]})
            return base_complete(system, user)

        self.ai.complete = complete
        ctx = self.context(auto_loop=True, experimental_selection=False, allow_short=short_entry, extra_env={
            "MARKETS": "IN", "BASE_CURRENCY": "INR", "PAPER_STARTING_CASH": "20000",
            "INDIA_SYNTHETIC_PAPER": "true", "PAPER_EXPLORATORY_AUTO_ENTRIES": "true",
            "INDIA_PAPER_MULTI_STRATEGY": "true" if multi else "false",
            "MAX_ORDER_NOTIONAL": "", "MAX_OPEN_POSITIONS": "3", "MAX_SLIPPAGE_BPS": "20",
            "PAPER_AUTO_LOOP_MARKET": "IN", "PAPER_AUTO_LOOP_UNIVERSE": "IN_NIFTY50",
            "PAPER_AUTO_LOOP_INTERVAL_MINUTES": "15",
            "INDIA_NIFTY50_CONSTITUENTS_FILE": str(constituents),
            "INDIA_NIFTY50_CONSTITUENTS_SHA256": sha256(constituents.read_bytes()).hexdigest(),
            "INDIA_KITE_INSTRUMENT_MASTER_FILE": str(master),
            "INDIA_KITE_INSTRUMENT_MASTER_SHA256": sha256(master.read_bytes()).hexdigest(),
            "RESEARCH_SESSIONS": json.dumps({"IN": {
                "opening_range_minutes": 15, "entry_cutoff": "15:00",
                "square_off": "15:20", "late_entry_start": "12:00"}}),
            **({"INDIA_SYNTHETIC_PAPER_SHORTS": "true", "PAPER_STARTING_CASH": "100000",
                "MAX_TOTAL_NOTIONAL_PCT": "0.75", "MAX_TRADES_PER_DAY": "10", "MAX_LEVERAGE": "1"}
               if short_entry else {}),
        })
        allocation = self.client(ctx).get("/portfolio", headers=HEADERS).json()["capital_allocation"]
        budget, per_trade = (95_000, 31_666.66) if short_entry else (15_000, 5_000)
        self.assertEqual(allocation["cash_reserve_inr"], 5_000)
        self.assertEqual(allocation["trading_budget_inr"], budget)
        self.assertEqual(allocation["maximum_concurrent_positions"], 3)
        self.assertEqual(allocation["maximum_investment_per_trade_inr"], per_trade)
        self.assertEqual(allocation["available_cash_inr"], budget)
        self.assertEqual(ctx.trade_proposals.sizing_limits.max_order_notional, per_trade)
        self.assertEqual(ctx.trade_proposals.risk_engine.limits.max_order_notional, per_trade)
        if multi:
            from stockmarket.core.models import SignalSide
            from stockmarket.core.persistence.database import DatabaseError
            from stockmarket.core.strategies.orb_vwap import entry_signal

            with patch.object(ctx.store.orders, "execution_state", side_effect=DatabaseError("DATABASE_LOCK_TIMEOUT")):
                with self.assertRaisesRegex(DatabaseError, "DATABASE_LOCK_TIMEOUT"):
                    with ctx.paper.paper_strategy_change():
                        self.fail("Preflight timeout must precede execution")
            self.assertEqual(ctx.store.db.query("SELECT * FROM execution_reservations"), [])
            orb = ctx.signal_generation.strategies["orb_vwap"]
            momentum = ctx.signal_generation.strategies["india_momentum"]
            self.addCleanup(patch.stopall)
            patch.object(orb, "evaluate", side_effect=lambda inst, bars, *_, **__: entry_signal(
                "orb_vwap", inst, bars.index[-1].to_pydatetime(), SignalSide.SELL, 98.0,
                ("ORB_BREAKOUT_BELOW",), stop_loss_pct=.004, take_profit_pct=.006,
                invalidation=())).start()
            patch.object(momentum, "evaluate", side_effect=lambda inst, bars, *_, **__: entry_signal(
                "india_momentum", inst, bars.index[-1].to_pydatetime(), SignalSide.SELL, 98.0,
                ("MOMENTUM_WITH_VOLUME",), stop_loss_pct=.004, take_profit_pct=.008,
                invalidation=())).start()
        self.clock.at = entry_at
        evidence = ctx.india_readiness.instrument_status(instrument.instrument_id)
        self.assertTrue(evidence["execution_eligible"], evidence)
        self.assertEqual(evidence["validation_scope"], "SYNTHETIC_PAPER_ONLY")
        self.assertFalse(evidence["checks"]["provider_validated"])
        self.assertFalse(evidence["checks"]["instrument_mapping_verified"])
        self.clock.at = session_open
        loop = ctx.paper_loop
        if wait_for_breakout or short_entry:
            ctx.autonomous_research.india_web_research = lambda symbols, _: (
                [{"symbol": "SUNPHARMA", "ranking": 1, "reasoning": "Fixture shortlist.",
                  "direction": "SHORT" if short_entry else "LONG",
                  "confidence": "medium", "sources": []}] if "SUNPHARMA" in symbols else [])
        monitor = loop.protective_monitor
        monitor.enable()
        self.assertEqual(monitor.run_once()["status"], "HEALTHY")
        with patch.object(loop, "tick", side_effect=loop._stop.set):
            loop._run()
        loop._stop.clear()
        self.assertTrue(monitor.status()["entry_ready"])
        if wait_for_breakout or short_entry:
            self.clock.at = entry_at
        while self.clock.at < entry_at:
            monitor.run_once()
            loop.tick()
            self.clock.at += timedelta(minutes=1)
        self.assertEqual(self.store.orders.all(), [])
        bars.price = 98.05 if short_entry else 101.95
        tick = loop.tick()
        self.assertEqual(tick["action"], "CYCLE", tick)
        self.assertEqual(loop.status()["progressive_research"]["batch"], 1)
        cycle = ctx.autonomous_paper_trading.get_run(tick["run_id"])
        candidate = next(row for row in cycle["candidates"] if row["candidate_id"] == instrument.instrument_id)
        if wait_for_breakout:
            research_id = cycle["payload"]["research_run_id"]
            generated = self.store.autonomous_research.get_candidate(research_id, instrument.instrument_id)
            self.assertEqual(candidate["status"], "NON_ACTIONABLE")
            self.assertIn("NO_CONFIRMED_BREAKOUT", generated["payload"]["signal_generation"]["reason"])
            self.assertEqual(self.store.orders.all(), [])
            self.clock.at = entry_at + timedelta(minutes=1)
            monitor.run_once()
            with patch.object(ctx.signal_generation.market_data, "get_ohlcv",
                              wraps=ctx.signal_generation.market_data.get_ohlcv) as fetch:
                loop.tick()
                self.assertTrue(all(call.args[1] != "5m" for call in fetch.call_args_list))
            same_bar = self.store.autonomous_research.get_candidate(research_id, instrument.instrument_id)
            self.assertEqual(same_bar["payload"]["signal_generation"]["generation_id"],
                             generated["payload"]["signal_generation"]["generation_id"])
            self.assertEqual(self.store.orders.all(), [])
            self.clock.at = entry_at + timedelta(minutes=5)
            monitor.run_once()
            loop.tick()
            orders = self.store.orders.all()
            self.assertEqual(len(orders), 1)
            self.assertEqual(orders[0]["side"], "BUY")
            self.assertEqual(orders[0]["status"], "ACCEPTED")
            self.clock.at += timedelta(minutes=1)
            bars.price = 102.0
            monitor.run_once()
            loop.tick()
            self.assertEqual(len(self.store.orders.all()), 1)
            self.assertEqual([fill["side"] for fill in self.store.fills.all()], ["BUY"])
            return
        self.assertEqual(candidate["status"], "COMPLETE",
                         candidate["payload"]["decision_trace"]["reason"])
        self.clock.at += timedelta(seconds=1)
        self.assertEqual(self.store.fills.all(), [])
        bars.price = 98.0 if short_entry else 102.0
        monitor.run_once()
        self.assertEqual([fill["side"] for fill in self.store.fills.all()], ["SELL" if short_entry else "BUY"])
        self.clock.at += timedelta(seconds=1)
        bars.price = exit_price
        monitor.run_once()
        opened, closed = self.store.fills.all()
        self.assertEqual(closed["side"], "BUY" if short_entry else "SELL")
        self.assertGreater(opened["fee"] + closed["fee"], 0)
        outcome, = self.client(ctx).get("/paper/outcomes", headers=HEADERS).json()["outcomes"]
        self.assertIn(exit_reason, outcome["exit_reasons"])
        gross = (closed["price"] - opened["price"]) * closed["quantity"] * (-1 if short_entry else 1)
        self.assertAlmostEqual(outcome["net_pnl"], gross - opened["fee"] - closed["fee"])
        self.assertGreater(outcome["expected_net_pnl"], 0)
        self.assertAlmostEqual(outcome["net_pnl_variance"], outcome["net_pnl"] - outcome["expected_net_pnl"])
        if multi:
            self.assertEqual(outcome["attribution"]["strategy_id"], "india_momentum")
            performance = self.client(ctx).get("/paper/strategy-performance", headers=HEADERS).json()
            self.assertEqual(set(performance["active_strategies"]),
                             {"orb_vwap", "india_momentum", "india_trend_pullback", "india_range_reversion"})
            summary, = performance["by_strategy"]
            self.assertEqual((summary["strategy_id"], summary["trade_count"], summary["win_rate"]),
                             ("india_momentum", 1, 1.0))
            self.assertAlmostEqual(summary["net_pnl"], outcome["net_pnl"])
            self.assertAlmostEqual(summary["expectancy"], outcome["net_pnl"])
            self.assertIsNone(summary["profit_factor"])
        if short_entry:
            self.assertEqual(outcome["side"], "SHORT")
            if exit_reason == "TAKE_PROFIT":
                self.assertGreater(outcome["net_pnl"], 0)
            else:
                self.assertLess(outcome["net_pnl"], 0)
            self.assertEqual(ctx.trade_proposals.sizing_limits.max_total_notional, 75_000)
            self.assertEqual(ctx.primary.portfolio.positions(), {})
            return
        self.clock.at = entry_at + timedelta(minutes=1)
        while self.clock.at < session_close:
            monitor.run_once()
            loop.tick()
            self.clock.at += timedelta(minutes=1)
        self.assertEqual(loop.tick()["action"], "MARKET_CLOSED")
        summary = loop.status()["shadow_learning"]["summary"]
        self.assertEqual(summary["counts"]["observed"], 50)
        self.assertGreaterEqual(summary["rows"][0]["samples"], 75)
        self.assertEqual(summary["ledger_facts"]["completed_trades"], 1)
        self.assertEqual(summary["ledger_facts"]["realized_net_inr"], round(outcome["net_pnl"], 2))
        self.assertEqual(summary["learning_status"], "COMPLETE")
        self.assertIsNotNone(loop.india_shadow.prior_learning())

    def test_experimental_result_cannot_be_reused_as_validated_selection(self):
        ctx = self.context(experimental_selection=False)
        run = ctx.autonomous_research.run(
            "US_ALL", idempotency_key="scope-isolation", as_of=AS_OF, top_n=1)
        self.assertEqual(run["candidates"][0]["stage"], "STRATEGY_SELECTED")
        self.assertEqual(run["selection_scope"], "EXPERIMENTAL_RESEARCH")
        from stockmarket.core.autonomous_research import IdempotencyConflict
        with self.assertRaises(IdempotencyConflict):
            ctx.autonomous_research.run(
                "US_ALL", idempotency_key="scope-isolation", as_of=AS_OF, top_n=1,
                validated_selection=True)
        self.assertEqual(self.store.orders.all(), [])

    def test_validated_resume_rejects_cached_experimental_selection(self):
        ctx = self.context(experimental_selection=False)
        run = ctx.autonomous_research.run(
            "US_ALL", idempotency_key="cached-experiment", as_of=AS_OF, top_n=1)
        self.assertEqual(run["candidates"][0]["stage"], "STRATEGY_SELECTED")
        saved = ctx.autonomous_research.repository.get_run(run["run_id"])
        request = dict(saved["payload"]["request"], selection_scope="VALIDATED_AUTOMATIC")
        resumed = ctx.autonomous_research._resume(saved, request)
        assessment = resumed["candidates"][0]["opportunity"]["assessment"]
        self.assertEqual(assessment["status"], "NO_VALIDATED_STRATEGY")
        self.assertIsNone(assessment["recommended_strategy"])
        self.assertEqual(self.store.orders.all(), [])

    def client(self, ctx):
        client = TestClient(create_app(ctx))
        self.addCleanup(client.close)
        return client

    def test_finnhub_configuration_builds_market_intelligence_without_network(self):
        env = dict(ENV, NEWS_PROVIDER="finnhub", FINNHUB_API_KEY="fixture-news-key")
        analyst = AIAnalyst(self.ai, clock=self.clock)
        ctx = build_context(
            load_settings(env), env, store=self.store,
            market_stats=market_stats, sector_of=lambda _: "TECHNOLOGY",
            research_analyst=analyst,
            research_strategies={"orb_vwap": OrbVwapStrategy()},
            clock=self.clock, market_data_provider=self.data,
        )
        self.addCleanup(ctx.market_data.close)
        self.assertIsNotNone(ctx.market_intelligence)
        self.assertIsNotNone(ctx.research_pipeline)
        producer = ctx.research_pipeline.news_evidence_producer
        self.assertIs(producer.analyst, analyst)
        self.assertEqual(producer.provider.name, "finnhub")
        self.assertIs(producer.repository, self.store.news)

    # -- helpers driving the real HTTP API ------------------------------------------------

    def run_research(self, client, key="e2e-run"):
        response = client.post("/research/autonomous", headers=HEADERS, json={
            "universe_id": "US_ALL", "idempotency_key": key,
            "as_of": AS_OF.isoformat(), "top_n": 1})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def propose(self, client, key="e2e-run"):
        run = self.run_research(client, key)
        self.assertEqual(run["status"], "COMPLETE")
        self.assertTrue(run["research_only"])
        self.assertEqual(run["execution"], "NOT_SUBMITTED")
        candidate = run["candidates"][0]["instrument_id"]
        self.assertEqual(candidate, self.instrument_id)
        base = f"/research/autonomous/{run['run_id']}/candidates/{candidate}"
        signal = client.post(f"{base}/signal", headers=HEADERS,
                             json={"evaluation_as_of": AS_OF.isoformat()})
        self.assertEqual(signal.status_code, 200, signal.text)
        self.assertEqual(signal.json()["execution"], "NOT_SUBMITTED")
        risk = client.post(f"{base}/risk", headers=HEADERS, json={})
        self.assertEqual(risk.status_code, 200, risk.text)
        proposal = risk.json()
        self.assertEqual(proposal["execution"], "NOT_SUBMITTED")
        return proposal

    def submit(self, client, proposal_id):
        return client.post(f"/intelligence/proposals/{proposal_id}/submit",
                           headers=HEADERS, json={"operator": "e2e-operator"})

    def state(self, client):
        portfolio = client.get("/portfolio", headers=HEADERS).json()
        positions = client.get("/positions", headers=HEADERS).json()["positions"]
        return {
            "orders": [(o["client_order_id"], o["status"], o["filled_quantity"])
                       for o in self.store.orders.all()],
            "fills": [(f["client_order_id"], f["quantity"], f["price"])
                      for f in self.store.fills.all()],
            "positions": [(p["instrument_id"], p["side"], p["quantity"]) for p in positions],
            "cash": portfolio["cash"],
            "realized_pnl": portfolio["realized_pnl"],
        }

    def assert_untouched(self, client, *, audit_orders=("REJECTED", "FAILED")):
        """No broker order, fill, position or cash change; only terminal audit order rows."""
        state = self.state(client)
        self.assertTrue(all(status in audit_orders and filled == 0
                            for _, status, filled in state["orders"]), state["orders"])
        self.assertEqual(self.store.paper_execution.all(), [])
        self.assertEqual(state["fills"], [])
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["cash"], {"USD": STARTING_CASH})

    # -- tests -----------------------------------------------------------------------------

    def test_actual_auto_loop_entry_exit_restart_and_no_duplicate_fill(self):
        ctx = self.context(auto_loop=True)
        client = self.client(ctx)
        tick = ctx.paper_loop.tick()
        self.assertEqual((tick["action"], tick.get("status")), ("CYCLE", "COMPLETE"), tick)
        orders = self.store.orders.all()
        self.assertEqual(len(orders), 1)
        entry = orders[0]
        self.assertEqual((entry["status"], entry["trade_intent"]), ("FILLED", "BUY"))
        trace = ctx.autonomous_paper_trading.get_run(tick["run_id"])["candidates"][0]["payload"]["decision_trace"]
        self.assertEqual(trace["final_status"], "FILLED")
        self.assertEqual(trace["client_order_id"], entry["client_order_id"])
        self.assertEqual(trace["strategy_version"], "1.0.0")
        self.assertIsNone(trace["rejection_code"])
        final_gate = trace["gate_outcomes"][-1]
        self.assertEqual(final_gate["quote"]["source"], self.data.name)
        self.assertEqual(final_gate["risk_decision"]["status"], "APPROVED")
        quantity, price = entry["filled_quantity"], entry["average_fill_price"]
        opened = self.state(client)
        self.assertEqual(opened["cash"]["USD"], STARTING_CASH - quantity * price)
        self.assertEqual(opened["positions"], [(self.instrument_id, "LONG", quantity)])
        self.assertEqual(len(opened["fills"]), 1)
        repeated = ctx.paper_loop.tick()
        self.assertEqual(repeated["action"], "EXITS_ONLY")
        self.assertEqual(self.state(client), opened)

        self.clock.at += timedelta(minutes=1)
        self.data.price = price - 2.0
        exited = ctx.paper_position_manager.manage()
        self.assertEqual(exited["positions"][0]["trigger_reason"], "STOP_LOSS")
        final = self.state(client)
        self.assertEqual(final["positions"], [])
        self.assertEqual(len(final["fills"]), 2)
        self.assertEqual(self.store.orders.all()[-1]["trade_intent"], "SELL_TO_CLOSE")
        self.assertAlmostEqual(final["realized_pnl"], -2.0 * quantity)
        self.assertAlmostEqual(final["cash"]["USD"], STARTING_CASH - 2.0 * quantity)
        outcomes = client.get("/paper/outcomes", headers=HEADERS).json()["outcomes"]
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["net_pnl"], -2.0 * quantity)
        self.assertEqual(outcomes[0]["attribution"]["strategy_version"], "1.0.0")
        self.assertEqual(outcomes[0]["attribution"]["timeframe"], "5m")
        execution = self.store.execution_records.for_order(entry["client_order_id"])
        generation = self.store.signal_generations.get_by_signal(execution["signal_id"])
        opportunity = self.store.research_runs.get_opportunity(generation["opportunity_id"])
        assessment = opportunity["payload"]["assessment"]
        decision = self.store.prospective.decision(assessment["assessment_id"])
        self.assertEqual(decision["opportunity_id"], generation["opportunity_id"])
        self.assertEqual(decision["strategy_catalog"]["orb_vwap"]["version"], "1.0.0")
        self.assertTrue(decision["features"])
        self.assertTrue(decision["data_provenance"])
        self.assertEqual(decision["risk_status"], "NOT_AUTHORIZED_BY_RESEARCH")
        self.assertEqual(set(outcomes[0]["fill_ids"]), {f["fill_id"] for f in self.store.fills.all()})
        self.assertIn("STOP_LOSS", outcomes[0]["exit_reasons"])
        metrics = client.get("/paper/strategy-performance", headers=HEADERS).json()["performance"]
        self.assertEqual(metrics[0]["trade_count"], 1)
        self.assertEqual(metrics[0]["sample_status"], "INSUFFICIENT_EVIDENCE")
        restarted = self.context(auto_loop=True)
        self.assertEqual(self.state(self.client(restarted)), final)
        self.assertEqual(restarted.outcome_feedback.process(), 0)
        self.assertEqual(len(self.store.paper_outcomes.recent()), 1)
        opportunity = self.store.research_runs.list_opportunities(limit=1)[0]
        snapshot_id = opportunity["payload"]["assessment"]["snapshot_id"]
        # The snapshot predates the close: replaying it cannot see the later loss.
        old_context = restarted.candidate_assessment._context(
            self.store.research_runs.get_snapshot(snapshot_id),
            restarted.candidate_assessment.strategies)
        self.assertEqual(old_context.outcome_feedback["performance"], [])
        before_calls = len(self.ai.users)
        later_run = self.client(restarted).post(
            "/research/autonomous", headers=HEADERS, json={
                "universe_id": "US_ALL", "idempotency_key": "post-outcome-research",
                "as_of": self.clock.at.isoformat(), "top_n": 1})
        self.assertEqual(later_run.status_code, 200, later_run.text)
        later_prompts = self.ai.users[before_calls:]
        self.assertEqual(len(later_prompts), 2)
        for prompt in later_prompts:
            self.assertIn('"outcome_feedback"', prompt)
            self.assertIn('"trade_count":1', prompt)
        assessment = later_run.json()["candidates"][0]["opportunity"]["assessment"]
        self.assertEqual(assessment["input_context"]["outcome_feedback"]["performance"][0]["trade_count"], 1)
        self.assertEqual(self.state(self.client(restarted)), final)
        self.assertTrue(restarted.recovery.recover().clean)
        self.assertEqual(restarted.paper_loop.tick()["run_id"], tick["run_id"])
        self.assertEqual(self.state(self.client(restarted)), final)

    def test_actual_auto_loop_no_trade_produces_no_order(self):
        self.data.intraday = ResearchData(breakout=False).intraday
        self.data.price = 100.0
        ctx = self.context(auto_loop=True)
        tick = ctx.paper_loop.tick()
        self.assertEqual((tick["action"], tick.get("status")), ("CYCLE", "COMPLETE"), tick)
        run = ctx.autonomous_paper_trading.get_run(tick["run_id"])
        self.assertTrue(run["candidates"])
        self.assertTrue(all(candidate["status"] in {"NON_ACTIONABLE", "RESEARCH_REJECTED"}
                            for candidate in run["candidates"]), run["candidates"])
        trace = run["candidates"][0]["payload"]["decision_trace"]
        self.assertEqual(trace["final_status"], "NO_TRADE")
        self.assertEqual(trace["rejection_code"], "NO_CONFIRMED_BREAKOUT")
        self.assertEqual(trace["strategy_version"], "1.0.0")
        self.assertEqual(trace["signal_result"]["intent"], "NO_TRADE")
        self.assertEqual(trace["execution"], "NOT_SUBMITTED")
        self.assertIsNone(trace["client_order_id"])
        self.assertEqual(len(trace["gate_outcomes"]), 4)
        self.assert_untouched(self.client(ctx), audit_orders=())

    def test_actual_auto_loop_short_and_eod_cover_survive_restart(self):
        from dataclasses import replace
        instrument = self.store.instruments.get(self.instrument_id)
        from stockmarket.api.bootstrap import instrument_from_row
        self.store.instruments.save(replace(instrument_from_row(instrument), shortable=True))
        self.data.intraday = self.data.frame(
            self.data.intraday.index, [100.0] * 29 + [98.0, 150.0],
            [1000.0] * 29 + [10000.0, 100000.0])
        self.data.price = 98.0
        self.ai = AdvisoryAI(bias="BEARISH")
        ctx = self.context(auto_loop=True, allow_short=True)
        tick = ctx.paper_loop.tick()
        self.assertEqual((tick["action"], tick.get("status")), ("CYCLE", "COMPLETE"), tick)
        entry = self.store.orders.all()[0]
        quantity = entry["filled_quantity"]
        self.assertEqual(entry["trade_intent"], "SHORT_SELL")
        self.assertEqual(ctx.paper.portfolio.cash["USD"], STARTING_CASH + quantity * 98.0)
        self.clock.at = AS_OF.replace(hour=19, minute=55)
        self.data.price = 97.0
        restarted = self.context(auto_loop=True, allow_short=True)
        flattened = restarted.paper_loop.tick()
        self.assertEqual(flattened["action"], "END_OF_DAY_FLATTEN")
        self.assertEqual(flattened["result"]["positions"][0]["status"], "FILLED")
        self.assertEqual(self.store.orders.all()[-1]["trade_intent"], "COVER")
        final = self.state(self.client(restarted))
        self.assertEqual(final["positions"], [])
        self.assertEqual(len(final["fills"]), 2)
        self.assertAlmostEqual(final["cash"]["USD"], STARTING_CASH + quantity)
        self.assertAlmostEqual(final["realized_pnl"], quantity)
        restarted.paper_loop.tick()
        self.assertEqual(self.state(self.client(restarted)), final)

    def assert_execution_quote_rejected(self, quote, code):
        ctx = self.context(auto_loop=True)
        ctx.paper_proposal_execution.quotes = lambda _: quote
        tick = ctx.paper_loop.tick()
        self.assertEqual((tick["action"], tick.get("status")), ("CYCLE", "COMPLETE"), tick)
        run = ctx.autonomous_paper_trading.get_run(tick["run_id"])
        candidate = run["candidates"][0]
        self.assertEqual(candidate["status"], "EXECUTION_REJECTED")
        self.assertEqual(candidate["payload"]["signal"]["status"], "SIGNAL_GENERATED")
        self.assertEqual(candidate["payload"]["risk"]["status"], "RISK_APPROVED")
        trace = candidate["payload"]["decision_trace"]
        self.assertEqual(trace["final_status"], "BLOCKED")
        self.assertEqual(trace["rejection_code"], code)
        self.assertEqual(trace["execution"], "NOT_SUBMITTED")
        self.assert_untouched(self.client(ctx), audit_orders=())

    def test_actual_loop_missing_execution_quote_is_rejected(self):
        self.assert_execution_quote_rejected(None, "EXECUTION_QUOTE_MISSING")

    def test_changed_strategy_configuration_blocks_previously_approved_proposal(self):
        from dataclasses import replace
        from stockmarket.core.paper_lifecycle import PaperLifecycleError

        ctx = self.context()
        client = self.client(ctx)
        proposal = self.propose(client)
        strategy = ctx.paper_proposal_execution.strategies["orb_vwap"]
        strategy.config = replace(strategy.config, allow_short=True)
        with self.assertRaises(PaperLifecycleError) as rejected:
            ctx.paper_proposal_execution.submit(
                proposal["proposal_id"], operator="fixture",
                sizing_mode="AUTOMATIC_SIZING", quantity=None)
        self.assertEqual(rejected.exception.code, "STRATEGY_CONFIGURATION_MISMATCH")
        self.assert_untouched(client, audit_orders=())

    def test_actual_loop_fresh_research_cannot_replace_stale_execution_quote(self):
        self.assert_execution_quote_rejected(
            (102.0, AS_OF - timedelta(minutes=6)), "EXECUTION_QUOTE_STALE")

    def test_actual_loop_ai_budget_exhaustion_never_creates_fallback_trade(self):
        ctx = self.context(auto_loop=True, token_budget=1)
        tick = ctx.paper_loop.tick()
        self.assertEqual(tick["action"], "RESEARCH_ONLY")
        self.assertEqual(tick["research"]["status"], "AI_UNAVAILABLE")
        self.assertEqual(self.ai.users, [])
        self.assert_untouched(self.client(ctx), audit_orders=())

    def test_protective_exit_continues_during_failed_entry_research(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from stockmarket.core.autonomous_paper_trading import AutonomousPaperCycleError
        from stockmarket.core.data.provider import DataUnavailable

        ctx = self.context(auto_loop=True)
        ctx.paper_loop.tick()
        self.assertEqual(len(self.store.fills.all()), 1)
        self.assertTrue(ctx.recovery.recover().clean)
        ctx.paper_loop.protective_monitor.enable()
        ctx.paper_loop.protective_monitor.recovery_complete = True
        self.assertEqual(ctx.paper_loop.protective_monitor.run_once()["status"], "HEALTHY")
        entered, release = Event(), Event()

        def failed_research(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("fixture research was not released")
            raise DataUnavailable("fixture entry research provider unavailable")

        with patch.object(ctx.autonomous_paper_trading.research, "run", side_effect=failed_research):
            with ThreadPoolExecutor(max_workers=1) as workers:
                future = workers.submit(
                    ctx.autonomous_paper_trading.run, "US_ALL",
                    idempotency_key="failed-research-with-open-position", operator="fixture")
                try:
                    self.assertTrue(entered.wait(5))
                    self.clock.at += timedelta(minutes=1)
                    self.data.price = 100.0
                    self.assertEqual(ctx.paper_loop.protective_monitor.run_once()["status"], "HEALTHY")
                    self.assertEqual(len(self.store.fills.all()), 2)
                    self.assertEqual(ctx.paper.portfolio.positions(), {})
                finally:
                    release.set()
                with self.assertRaisesRegex(AutonomousPaperCycleError, "entry research provider unavailable"):
                    future.result(timeout=5)
        self.assertEqual(len(self.store.orders.all()), 2)
        self.assertEqual(self.store.orders.all()[-1]["trade_intent"], "SELL_TO_CLOSE")

    def test_monitoring_orders_and_fills_is_read_only(self):
        ctx = self.context(auto_loop=True)
        ctx.paper_loop.tick()
        client = self.client(ctx)
        before, calls = self.state(client), len(self.ai.users)
        for route in ("/paper/loop", "/paper/cycles", "/orders", "/portfolio",
                      "/positions", "/signals", "/paper/fills", "/recovery"):
            response = client.get(route, headers=HEADERS)
            self.assertEqual(response.status_code, 200, response.text)
            if route == "/paper/fills":
                self.assertEqual(response.json()["trading_mode"], "PAPER")
                self.assertEqual(len(response.json()["fills"]), 1)
        self.assertEqual(self.state(client), before)
        self.assertEqual(len(self.ai.users), calls)

    def test_stale_second_context_cannot_submit_using_old_cash_or_positions(self):
        first = self.context()
        second = self.context()
        client = self.client(first)
        proposal = self.propose(client)
        self.assertEqual(self.submit(client, proposal["proposal_id"]).status_code, 200)
        before = self.state(client)
        from stockmarket.core.trading_service import OrderTicket
        from stockmarket.core.models import OrderSide, OrderType, TradeIntent
        with self.assertRaisesRegex(RuntimeError, "EXECUTION_STATE_STALE"):
            second.paper.submit(OrderTicket(
                self.instrument_id, OrderSide.BUY, 1, OrderType.MARKET, "manual",
                client_order_id="stale-worker",
                trade_intent=TradeIntent.BUY))
        self.assertEqual(self.state(client), before)
        self.assertTrue(second.gate.halted)
        restarted = self.context()
        self.assertTrue(restarted.recovery.recover().clean)
        self.assertEqual(self.state(self.client(restarted)), before)

    def test_recovery_does_not_touch_an_active_execution_claim(self):
        ctx = self.context()
        self.store.execution_reservations.acquire("PAPER", "active-worker", self.clock())
        report = ctx.recovery.recover()
        self.assertFalse(report.clean)
        self.assertEqual(report.discrepancies[0].kind, "EXECUTION_RESERVED")
        self.assertEqual(report.orders_restored, 0)
        self.assertEqual(self.store.db.query("SELECT owner_id FROM execution_reservations"),
                         [{"owner_id": "active-worker"}])
        self.assertEqual(self.store.fills.all(), [])
        self.assertTrue(ctx.gate.halted)

    def test_research_to_paper_round_trip_survives_restart(self):
        client = self.client(self.context())

        unauthenticated = client.post("/research/autonomous", json={
            "universe_id": "US_ALL", "idempotency_key": "no-token"})
        self.assertEqual(unauthenticated.status_code, 401)

        proposal = self.propose(client)
        self.assertEqual(proposal["decision"]["status"], "APPROVED")
        self.assertEqual(proposal["provenance"]["signal_summary"]["intent"], "BUY")
        entry_price = proposal["entry_price"]
        self.assertIsNotNone(self.store.trade_proposals.get_by_id(proposal["proposal_id"]))
        self.assert_untouched(client, audit_orders=())

        self.data.price = entry_price
        submitted = self.submit(client, proposal["proposal_id"])
        self.assertEqual(submitted.status_code, 200, submitted.text)
        order = submitted.json()["order"]
        self.assertEqual((order["status"], order["trade_intent"], order["side"]),
                         ("FILLED", "BUY", "BUY"))
        quantity = order["filled_quantity"]
        self.assertGreater(quantity, 0)
        after_entry = self.state(client)
        self.assertEqual(after_entry["positions"], [(self.instrument_id, "LONG", quantity)])
        self.assertEqual(after_entry["cash"], {"USD": STARTING_CASH - quantity * entry_price})
        self.assertEqual(len(after_entry["fills"]), 1)
        self.assertEqual([p["instrument_id"] for p in self.store.positions.all()],
                         [self.instrument_id])
        self.assertIsNotNone(self.store.pnl.latest())

        retry = self.submit(client, proposal["proposal_id"])
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertTrue(retry.json()["duplicate"])
        self.assertEqual(self.state(client), after_entry)

        self.clock.at = AS_OF + timedelta(minutes=5)
        self.data.price = entry_price + 0.1
        monitored = client.post("/paper/positions/manage", headers=HEADERS)
        self.assertEqual(monitored.status_code, 200, monitored.text)
        self.assertEqual(monitored.json()["positions"][0]["status"], "MONITORED")

        self.clock.at = AS_OF + timedelta(minutes=10)
        target = proposal["provenance"]["signal_summary"]["target_price"]
        self.data.price = round(target + 0.3, 2)
        managed = client.post("/paper/positions/manage", headers=HEADERS)
        self.assertEqual(managed.status_code, 200, managed.text)
        exit_outcome = managed.json()["positions"][0]
        self.assertEqual(exit_outcome["trigger_reason"], "TAKE_PROFIT")
        exit_order = exit_outcome["order"]
        self.assertEqual((exit_order["status"], exit_order["trade_intent"], exit_order["side"]),
                         ("FILLED", "SELL_TO_CLOSE", "SELL"))
        expected_pnl = round(quantity * (self.data.price - entry_price), 6)
        final = self.state(client)
        self.assertEqual(final["positions"], [])
        self.assertAlmostEqual(final["realized_pnl"], expected_pnl, places=6)
        self.assertAlmostEqual(final["cash"]["USD"], STARTING_CASH + expected_pnl, places=6)
        self.assertEqual(len(final["orders"]), 2)
        self.assertEqual(len(final["fills"]), 2)
        self.assertEqual(self.store.positions.all(), [])

        repeat_manage = client.post("/paper/positions/manage", headers=HEADERS)
        self.assertEqual(repeat_manage.json()["positions"], [])
        self.assertEqual(self.state(client), final)

        # Restart: a fresh production composition over the same durable store.
        restarted = self.client(self.context())
        self.assertEqual(self.state(restarted), final)
        reconciled = restarted.post("/recovery/reconcile", headers=HEADERS)
        self.assertEqual(reconciled.status_code, 200, reconciled.text)
        self.assertTrue(reconciled.json()["clean"], reconciled.json())
        retry_after_restart = self.submit(restarted, proposal["proposal_id"])
        self.assertEqual(retry_after_restart.status_code, 200, retry_after_restart.text)
        self.assertTrue(retry_after_restart.json()["duplicate"])
        self.assertEqual(self.state(restarted), final)

    def test_restart_with_open_position_restores_and_exits(self):
        client = self.client(self.context())
        proposal = self.propose(client)
        self.data.price = proposal["entry_price"]
        self.assertEqual(self.submit(client, proposal["proposal_id"]).status_code, 200)
        before = self.state(client)

        restarted = self.client(self.context())
        self.assertEqual(self.state(restarted), before)
        self.assertTrue(restarted.post("/recovery/reconcile", headers=HEADERS).json()["clean"])

        self.clock.at = AS_OF + timedelta(minutes=5)
        self.data.price = round(proposal["provenance"]["signal_summary"]["stop_price"] - 0.1, 2)
        managed = restarted.post("/paper/positions/manage", headers=HEADERS)
        self.assertEqual(managed.status_code, 200, managed.text)
        outcome = managed.json()["positions"][0]
        self.assertEqual(outcome["trigger_reason"], "STOP_LOSS")
        self.assertEqual(outcome["order"]["trade_intent"], "SELL_TO_CLOSE")
        final = self.state(restarted)
        self.assertEqual(final["positions"], [])
        self.assertLess(final["realized_pnl"], 0)

    def test_stale_quote_at_submission_creates_no_order(self):
        client = self.client(self.context())
        proposal = self.propose(client)
        self.data.price = proposal["entry_price"]
        self.data.quote_at = AS_OF - timedelta(hours=1)
        response = self.submit(client, proposal["proposal_id"])
        self.assertIn(response.status_code, {409, 422}, response.text)
        self.assert_untouched(client)

    def test_risk_rejection_creates_no_order(self):
        env = dict(ENV, MAX_ORDER_NOTIONAL="100")
        ctx = build_context(
            load_settings(env), env, store=self.store,
            market_stats=market_stats, sector_of=lambda _: "TECHNOLOGY",
            research_analyst=AIAnalyst(self.ai, clock=self.clock),
            research_strategies={"orb_vwap": OrbVwapStrategy()},
            clock=self.clock, market_data_provider=self.data,
        )
        self.addCleanup(ctx.market_data.close)
        client = self.client(ctx)
        proposal = self.propose(client)
        self.assertEqual(proposal["decision"]["status"], "REJECTED")
        self.assertIsNone(proposal["proposal_id"])
        self.data.price = proposal["entry_price"]
        response = self.submit(client, "not-an-approved-proposal")
        self.assertEqual(response.status_code, 404, response.text)
        self.assert_untouched(client, audit_orders=())

    def test_duplicate_research_request_with_different_payload_conflicts(self):
        client = self.client(self.context())
        first = self.run_research(client, "dup-key")
        again = self.run_research(client, "dup-key")
        self.assertEqual(again["run_id"], first["run_id"])
        conflict = client.post("/research/autonomous", headers=HEADERS, json={
            "universe_id": "US_ALL", "idempotency_key": "dup-key",
            "as_of": (AS_OF - timedelta(minutes=5)).isoformat(), "top_n": 1})
        self.assertEqual(conflict.status_code, 422, conflict.text)
        self.assertIn("idempotency_key", conflict.text)
        self.assert_untouched(client, audit_orders=())

    def test_interrupted_fill_write_rolls_back_and_retry_is_idempotent(self):
        client = self.client(self.context())
        proposal = self.propose(client)
        self.data.price = proposal["entry_price"]
        original_save = self.store.fills.save

        def interrupted(*_args, **_kwargs):
            raise RuntimeError("simulated durable fill write failure")

        self.store.fills.save = interrupted
        try:
            failed = self.submit(client, proposal["proposal_id"])
        finally:
            self.store.fills.save = original_save
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(failed.json()["execution"], "PAPER_ORDER_FAILED")
        self.assertIn("SUBMIT_FAILED_STATE_UNKNOWN", failed.json()["order"]["error"])
        self.assert_untouched(client)

        restarted = self.client(self.context())
        # Reconciliation proves the durable executor never accepted the order and
        # authorizes exactly one safe retry with the same client order id.
        reconciled = restarted.post("/recovery/reconcile", headers=HEADERS)
        self.assertEqual(reconciled.status_code, 200, reconciled.text)
        retry = self.submit(restarted, proposal["proposal_id"])
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["execution"], "PAPER_ORDER_CREATED")
        self.assertEqual(retry.json()["order"]["status"], "FILLED")
        after_retry = self.state(restarted)
        self.assertEqual(len(after_retry["orders"]), 1)
        self.assertEqual(len(after_retry["fills"]), 1)
        self.assertEqual(len(self.store.paper_execution.all()), 1)
        self.assertIsNotNone(self.store.pnl.latest())

        again = self.submit(self.client(self.context()), proposal["proposal_id"])
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["duplicate"])
        self.assertEqual(self.state(restarted), after_retry)

    def test_kill_switch_blocks_entry_without_mutation(self):
        client = self.client(self.context())
        proposal = self.propose(client)
        self.data.price = proposal["entry_price"]
        triggered = client.post("/kill-switch/trigger", headers=HEADERS, json={
            "operator": "e2e-operator", "reason": "integration test halt"})
        self.assertEqual(triggered.status_code, 200, triggered.text)
        blocked = self.submit(client, proposal["proposal_id"])
        self.assertEqual(blocked.status_code, 200, blocked.text)
        self.assertEqual(blocked.json()["execution"], "PAPER_ORDER_REJECTED")
        self.assertIn("KILL_SWITCH", blocked.json()["order"]["error"])
        self.assert_untouched(client, audit_orders=("REJECTED",))

    # -- opt-in paper auto loop ---------------------------------------------------------

    def loop_context(self, **overrides):
        env = dict(ENV, **overrides)
        ctx = build_context(
            load_settings(env), env, store=self.store,
            market_stats=market_stats, sector_of=lambda _: "TECHNOLOGY",
            research_analyst=AIAnalyst(self.ai, clock=self.clock),
            research_strategies={"orb_vwap": OrbVwapStrategy()},
            clock=self.clock, market_data_provider=self.data,
        )
        self.addCleanup(ctx.market_data.close)
        return ctx

    def test_paper_loop_is_disabled_by_default(self):
        ctx = self.context()
        self.assertIsNone(ctx.paper_loop)
        response = self.client(ctx).get("/paper/loop", headers=HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["state"], "DISABLED")

    def test_paper_loop_is_built_from_env_but_only_started_with_the_app(self):
        ctx = self.loop_context(PAPER_AUTO_LOOP="true", PAPER_AUTO_LOOP_TOP_N="2",
                                PAPER_AUTO_LOOP_INTERVAL_MINUTES="30")
        status = ctx.paper_loop.status()
        self.assertEqual((status["state"], status["trading_mode"]), ("IDLE", "PAPER"))
        self.assertEqual((status["universe_id"], status["market"]), ("US_ALL", "US"))
        self.assertEqual((status["top_n"], status["interval_minutes"]), (2, 30))

        client = self.client(ctx)
        self.assertEqual(client.get("/paper/loop").status_code, 401)
        self.assertEqual(client.get("/paper/loop", headers=HEADERS).json()["state"], "IDLE")

        started, stopped = [], []
        ctx.paper_loop.start = lambda: started.append(True)
        ctx.paper_loop.stop = lambda: stopped.append(True)
        with TestClient(create_app(ctx)):
            self.assertEqual(started, [True])
        self.assertEqual(stopped, [True])

    def test_polling_loop_does_not_use_the_continuous_feed_staleness_trigger(self):
        self.assertTrue(self.context().markets.is_regular_session("US", self.clock()))
        codes = {code for code, _ in self.context().monitor.evaluate()}
        self.assertIn("STALE_MARKET_DATA", codes)
        loop_codes = {code for code, _ in self.loop_context(PAPER_AUTO_LOOP="true").monitor.evaluate()}
        self.assertNotIn("STALE_MARKET_DATA", loop_codes)

    def test_unsafe_paper_loop_configuration_fails_closed(self):
        for overrides in ({"PAPER_AUTO_LOOP": "yes"},
                          {"PAPER_AUTO_LOOP": "true", "PAPER_AUTO_LOOP_MARKET": "IN"},
                          {"PAPER_AUTO_LOOP": "true", "PAPER_AUTO_LOOP_INTERVAL_MINUTES": "0"},
                          {"PAPER_AUTO_LOOP": "true", "PAPER_AUTO_LOOP_TOP_N": "many"}):
            with self.subTest(overrides=overrides), self.assertRaises(ConfigurationError):
                self.loop_context(**overrides)


if __name__ == "__main__":
    unittest.main()
