from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from unittest import TestCase
from unittest.mock import Mock

from stockmarket.core.brokers import BrokerError, BrokerRejected, PaperBroker
from stockmarket.core.executors import TradingMode
from stockmarket.core.india_charges import estimate_cnc_leg
from stockmarket.core.models import OrderSide, OrderStatus, OrderType, TradeIntent
from stockmarket.core.order_management import ManagedOrder
from stockmarket.core.persistence import SQLiteDatabase, Store, migrate
from stockmarket.core.portfolio import PortfolioManager
from stockmarket.core.persistence.database import DatabaseError
from stockmarket.core.trading_service import TradingService

from test_trade_intent import NOW, make_instrument


class ExecutionReservationTests(TestCase):
    def test_protection_preparation_timeout_does_not_take_execution_reservation(self):
        service = object.__new__(TradingService)
        service.mode = TradingMode.PAPER
        service._submit_lock = RLock()
        service.paper_strategy_change = Mock()
        with self.assertRaisesRegex(DatabaseError, "DATABASE_LOCK_TIMEOUT"):
            with service.paper_monitoring(0.1):
                raise DatabaseError("DATABASE_LOCK_TIMEOUT")
        service.paper_strategy_change.assert_not_called()

    def test_separate_database_connections_cannot_acquire_same_account(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "paper.db")
            first, second = SQLiteDatabase(path), SQLiteDatabase(path)
            try:
                migrate(first)
                one, two = Store(first), Store(second)
                one.execution_reservations.acquire("PAPER", "first-worker", NOW)
                for at in (NOW, NOW + timedelta(minutes=6)):
                    with self.assertRaisesRegex(ValueError, "EXECUTION_RESERVED"):
                        two.execution_reservations.acquire("PAPER", "second-worker", at)
                with self.assertRaisesRegex(ValueError, "EXECUTION_RESERVED"):
                    two.execution_reservations.recover(NOW)
                one.execution_reservations.finish("PAPER", "not-owner", failed=False)
                with self.assertRaises(ValueError):
                    two.execution_reservations.acquire("PAPER", "second-worker", NOW)
                self.assertEqual(two.execution_reservations.recover(
                    NOW + timedelta(minutes=6)), ["PAPER"])
                two.execution_reservations.acquire("PAPER", "second-worker", NOW + timedelta(minutes=6))
                one.execution_reservations.finish("PAPER", "first-worker", failed=False)
                self.assertEqual(first.query("SELECT owner_id FROM execution_reservations"),
                                 [{"owner_id": "second-worker"}])
            finally:
                first.close()
                second.close()


class PaperQuoteBoundaryTests(TestCase):
    def setUp(self):
        self.at = NOW
        self.instrument = make_instrument()
        self.portfolio = PortfolioManager("USD", 10_000)
        self.broker = PaperBroker(self.portfolio, {self.instrument.instrument_id: self.instrument},
                                  clock=lambda: self.at)
        self.broker.connect()
        self.broker.update_price(self.instrument.instrument_id, 100.0, NOW)

    def order(self, **values):
        order = ManagedOrder(
            client_order_id="entry", broker_order_id=None, instrument_id=self.instrument.instrument_id,
            symbol=self.instrument.symbol, side=OrderSide.BUY, quantity=10,
            order_type=OrderType.MARKET, limit_price=None, stop_price=None,
            timestamp=self.at, strategy="fixture", signal_id=None, risk_decision_id=None,
            status=OrderStatus.SUBMITTED, trade_intent=TradeIntent.BUY)
        return replace(order, **values)

    def test_stale_cached_quote_cannot_fill_new_market_order(self):
        self.at += timedelta(seconds=61)
        with self.assertRaisesRegex(BrokerRejected, "stale"):
            self.broker.submit_order(self.order())
        self.assertEqual(self.portfolio.fills, ())
        self.assertEqual(self.portfolio.cash["USD"], 10_000)

    def test_market_paper_fill_waits_for_book_and_buys_at_ask(self):
        self.broker.execution_book = lambda _: None
        self.broker.submit_order(self.order())
        self.assertEqual(self.portfolio.fills, ())
        self.broker.execution_book = lambda _: (99.9, 100.2)
        self.broker.update_price(self.instrument.instrument_id, 100.0, NOW)
        self.assertEqual(self.portfolio.fills[0].price, 100.2)

    def test_india_cnc_simulated_target_and_stop_book_fees_and_net_cash(self):
        instrument = replace(self.instrument, instrument_id="XNSE:TEST", symbol="TEST",
                             exchange="XNSE", market="IN", timezone="Asia/Kolkata",
                             currency="INR")
        for exit_price, kind in ((100.8, OrderType.LIMIT), (99.6, OrderType.STOP)):
            with self.subTest(kind=kind):
                portfolio = PortfolioManager("INR", 20_000)
                estimator = lambda qty, price, side: estimate_cnc_leg(
                    qty, price, sell=side is OrderSide.SELL, delivery=False)
                broker = PaperBroker(portfolio, {instrument.instrument_id: instrument},
                                     clock=lambda: self.at, fee_estimator=estimator)
                self.at = NOW
                broker.connect()
                broker.update_price(instrument.instrument_id, 100, NOW)
                broker.submit_order(self.order(quantity=50, instrument_id=instrument.instrument_id,
                                               symbol=instrument.symbol))
                close = broker.submit_order(self.order(
                    client_order_id="close", quantity=50, order_type=kind, side=OrderSide.SELL,
                    instrument_id=instrument.instrument_id, symbol=instrument.symbol,
                    trade_intent=TradeIntent.SELL_TO_CLOSE,
                    limit_price=exit_price if kind is OrderType.LIMIT else None,
                    stop_price=exit_price if kind is OrderType.STOP else None))
                self.at = NOW + timedelta(seconds=1)
                broker.update_price(instrument.instrument_id, exit_price, self.at)
                self.assertEqual(broker.order_status(close).status, OrderStatus.FILLED)
                self.assertEqual(portfolio.positions(), {})
                fees = estimator(50, 100, OrderSide.BUY) + estimator(50, exit_price, OrderSide.SELL)
                self.assertAlmostEqual(portfolio.fees, fees)
                self.assertAlmostEqual(portfolio.cash_base - 20_000, (exit_price - 100) * 50 - fees)

    def test_fixed_india_cumulative_loss_blocks_entries_but_allows_exit(self):
        self._check_fixed_india_loss("cumulative")

    def test_fixed_india_daily_loss_blocks_entries_but_allows_exit(self):
        self._check_fixed_india_loss("daily")

    def test_india_flat_portfolio_rolls_daily_loss_without_an_order(self):
        instrument = replace(self.instrument, instrument_id="XNSE:TEST", symbol="TEST",
                             exchange="XNSE", market="IN", timezone="Asia/Kolkata", currency="INR")
        portfolio = PortfolioManager("INR", 100_000, timezone="Asia/Kolkata")
        portfolio.period_clock = lambda: self.at
        portfolio.apply_fill(instrument, OrderSide.BUY, 10, 100, self.at)
        portfolio.apply_fill(instrument, OrderSide.SELL, 10, 90, self.at)
        self.assertEqual(portfolio.daily_pnl, -100)
        self.at += timedelta(days=3)
        self.assertEqual(portfolio.daily_pnl, 0)
        self.assertEqual(portfolio.realized_pnl, -100)

    def test_india_paper_gap_cannot_fill_above_notional_limit(self):
        instrument = replace(self.instrument, instrument_id="XNSE:TEST", symbol="TEST",
                             exchange="XNSE", market="IN", timezone="Asia/Kolkata", currency="INR")
        portfolio = PortfolioManager("INR", 20_000)
        broker = PaperBroker(portfolio, {instrument.instrument_id: instrument},
                             clock=lambda: self.at, max_entry_notional_inr=5000)
        broker.connect()
        broker.update_price(instrument.instrument_id, 99, self.at)
        order = self.order(instrument_id=instrument.instrument_id, symbol=instrument.symbol,
                           quantity=50, order_type=OrderType.STOP, stop_price=100)
        pending = broker.submit_order(order)
        self.at += timedelta(seconds=1)
        broker.update_price(instrument.instrument_id, 101, self.at)
        self.assertEqual(broker.order_status(pending).error, "PAPER_ENTRY_FILL_EXCEEDS_NOTIONAL_LIMIT")
        self.assertFalse(portfolio.fills)

    def test_india_short_fill_cannot_exceed_gross_exposure_cap(self):
        base = replace(self.instrument, exchange="XNSE", market="IN", timezone="Asia/Kolkata",
                       currency="INR", shortable=True)
        first, second, short = [
            replace(base, instrument_id=f"XNSE:{symbol}", symbol=symbol)
            for symbol in ("FIRST", "SECOND", "SHORT")]
        portfolio = PortfolioManager("INR", 100_000)
        broker = PaperBroker(portfolio, {i.instrument_id: i for i in (first, second, short)},
                             clock=lambda: self.at, max_entry_notional_inr=25_000,
                             max_entry_gross_exposure_inr=75_000)
        broker.connect()
        for instrument in (first, second):
            broker.update_price(instrument.instrument_id, 100, self.at)
            broker.submit_order(self.order(client_order_id=instrument.symbol, quantity=250,
                                           instrument_id=instrument.instrument_id, symbol=instrument.symbol))
        broker.update_price(first.instrument_id, 104, self.at)
        broker.update_price(short.instrument_id, 101, self.at)
        pending = broker.submit_order(self.order(
            client_order_id="short", instrument_id=short.instrument_id, symbol=short.symbol, quantity=245,
            side=OrderSide.SELL, trade_intent=TradeIntent.SHORT_SELL, order_type=OrderType.STOP, stop_price=100))
        broker.update_price(short.instrument_id, 100, self.at)
        self.assertEqual(broker.order_status(pending).error, "PAPER_ENTRY_FILL_EXCEEDS_GROSS_EXPOSURE_LIMIT")
        self.assertNotIn(short.instrument_id, portfolio.positions())

    def _check_fixed_india_loss(self, scope):
        instrument = replace(self.instrument, instrument_id="XNSE:TEST", symbol="TEST",
                             exchange="XNSE", market="IN", timezone="Asia/Kolkata", currency="INR")
        portfolio = PortfolioManager("INR", 20_000)
        broker = PaperBroker(portfolio, {instrument.instrument_id: instrument},
                             clock=lambda: self.at, **{f"{scope}_loss_limit_inr": 500})
        broker.connect()
        broker.update_price(instrument.instrument_id, 100, self.at)
        order = self.order(instrument_id=instrument.instrument_id, symbol=instrument.symbol, quantity=50)
        broker.submit_order(order)
        pending = broker.submit_order(replace(order, client_order_id="resting",
                                              order_type=OrderType.LIMIT, limit_price=89))
        self.at += timedelta(seconds=1)
        broker.update_price(instrument.instrument_id, 90, self.at)
        broker.submit_order(replace(order, client_order_id="exit", side=OrderSide.SELL,
                                    trade_intent=TradeIntent.SELL_TO_CLOSE))
        self.assertEqual(portfolio.realized_pnl, -500)
        with self.assertRaisesRegex(BrokerRejected, f"PAPER_{scope.upper()}_LOSS_LIMIT_REACHED"):
            broker.submit_order(replace(order, client_order_id="new"))
        self.at += timedelta(seconds=1)
        broker.update_price(instrument.instrument_id, 89, self.at)
        self.assertEqual(broker.order_status(pending).status, OrderStatus.REJECTED)
        self.assertFalse(portfolio.positions())

    def test_invalid_quote_updates_cannot_mark_or_fill_resting_order(self):
        broker_id = self.broker.submit_order(self.order(
            order_type=OrderType.LIMIT, limit_price=99.0))
        self.at += timedelta(minutes=2)
        for timestamp in (NOW, self.at + timedelta(seconds=1), self.at.replace(tzinfo=None)):
            with self.subTest(timestamp=timestamp):
                with self.assertRaises(BrokerError):
                    self.broker.update_price(self.instrument.instrument_id, 98.0, timestamp)
                self.assertEqual(self.broker.order_status(broker_id).filled_quantity, 0)
                self.assertEqual(self.portfolio.fills, ())
        self.broker.modify_order(broker_id, limit_price=101.0)
        self.assertEqual(self.portfolio.fills, ())
        self.broker.update_price(self.instrument.instrument_id, 98.0, self.at)
        self.assertEqual(self.broker.order_status(broker_id).filled_quantity, 10)
        self.assertEqual(len(self.portfolio.fills), 1)

    def test_long_and_short_cash_fees_and_realized_pnl(self):
        for side, entry_intent, exit_intent, exit_price, expected_cash in (
            (OrderSide.BUY, TradeIntent.BUY, TradeIntent.SELL_TO_CLOSE, 102.0, 10_017.98),
            (OrderSide.SELL, TradeIntent.SHORT_SELL, TradeIntent.COVER, 98.0, 10_018.02),
        ):
            with self.subTest(intent=entry_intent):
                portfolio = PortfolioManager("USD", 10_000)
                broker = PaperBroker(portfolio, {self.instrument.instrument_id: self.instrument},
                                     fee_rate=0.001, clock=lambda: NOW)
                broker.connect()
                broker.update_price(self.instrument.instrument_id, 100.0, NOW)
                broker.submit_order(self.order(side=side, trade_intent=entry_intent))
                signed = 1 if side is OrderSide.BUY else -1
                self.assertAlmostEqual(portfolio.cash["USD"], 10_000 - signed * 1000 - 1)
                broker.update_price(self.instrument.instrument_id, exit_price, NOW)
                broker.submit_order(self.order(
                    client_order_id="close", side=exit_intent.order_side, trade_intent=exit_intent))
                self.assertEqual(portfolio.positions(), {})
                self.assertEqual(len(portfolio.fills), 2)
                self.assertAlmostEqual(portfolio.cash["USD"], expected_cash)
                self.assertAlmostEqual(portfolio.realized_pnl, 20.0)
                self.assertAlmostEqual(portfolio.fees, 1 + exit_price * 10 * 0.001)
                self.assertAlmostEqual(portfolio.realized_pnl - portfolio.fees, expected_cash - 10_000)

    def test_resting_fill_and_executor_state_roll_back_together_on_persistence_failure(self):
        database = SQLiteDatabase()
        self.addCleanup(database.close)
        migrate(database)
        store = Store(database)
        store.instruments.save(self.instrument)

        def interrupted(fill):
            store.fills.save(fill)
            raise RuntimeError("injected persistence interruption")

        self.portfolio.on_fill = interrupted
        broker = PaperBroker(
            self.portfolio, {self.instrument.instrument_id: self.instrument},
            clock=lambda: self.at, execution_repository=store.paper_execution,
            fills_repository=store.fills)
        broker.connect()
        broker.update_price(self.instrument.instrument_id, 100.0, self.at)
        broker_id = broker.submit_order(self.order(order_type=OrderType.LIMIT, limit_price=99.0))
        with self.assertRaisesRegex(RuntimeError, "persistence interruption"):
            broker.update_price(self.instrument.instrument_id, 98.0, self.at)
        self.assertEqual(self.portfolio.cash["USD"], 10_000)
        self.assertEqual(self.portfolio.fills, ())
        self.assertEqual(self.portfolio.positions(), {})
        self.assertEqual(store.fills.all(), [])
        self.assertEqual(store.paper_execution.get_by_broker_order_id(broker_id)["status"], "ACCEPTED")
        self.assertEqual(broker.order_status(broker_id).filled_quantity, 0)
        self.portfolio.on_fill = store.fills.save
        broker.update_price(self.instrument.instrument_id, 98.0, self.at)
        broker.update_price(self.instrument.instrument_id, 97.0, self.at)
        self.assertEqual(len(store.fills.all()), 1)
        self.assertEqual(len(self.portfolio.fills), 1)
        self.assertEqual(broker.order_status(broker_id).filled_quantity, 10)
