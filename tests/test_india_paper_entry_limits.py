from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from stockmarket.core.brokers import BrokerRejected, PaperBroker
from stockmarket.core.executors import TradingMode
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass, OrderSide, OrderStatus, OrderType, TradeIntent
from stockmarket.core.order_management import ManagedOrder
from stockmarket.core.paper_loop import PaperLoopSettings, PaperTradingLoop
from stockmarket.core.portfolio import PortfolioManager

AT = datetime(2026, 12, 9, 5, tzinfo=UTC)


def instrument(symbol):
    return default_markets().get("IN").instrument(
        symbol, mic="XNSE", tick_size=.05, asset_class=AssetClass.EQUITY)


def test_opening_counter_uses_order_identity_and_first_fill_date():
    first, second = instrument("TEST"), instrument("TESTTWO")
    p = PortfolioManager("INR", 100_000, timezone="Asia/Kolkata")
    def fill(inst, side, quantity, stamp, oid, seq):
        p.apply_fill(inst, side, quantity, 100, stamp, client_order_id=oid, fill_sequence=seq)
    fill(first, OrderSide.BUY, 2, AT, "long", 1)
    fill(first, OrderSide.BUY, 3, AT + timedelta(seconds=1), "long", 2)
    fill(first, OrderSide.SELL, 5, AT + timedelta(seconds=2), "exit", 1)
    fill(second, OrderSide.SELL, 2, AT + timedelta(seconds=3), "short", 1)
    tomorrow = AT + timedelta(days=1)
    fill(second, OrderSide.SELL, 1, tomorrow, "short", 2)
    fill(second, OrderSide.BUY, 3, tomorrow + timedelta(seconds=1), "cover", 1)
    fill(first, OrderSide.BUY, 1, tomorrow + timedelta(seconds=2), "new", 1)
    assert p.opening_trade_count(AT + timedelta(minutes=1)) == 2
    assert p.opening_trade_count(tomorrow + timedelta(minutes=1)) == 1


def order(i, key, side, intent, *, kind=OrderType.MARKET, stop=None):
    return ManagedOrder(client_order_id=key, broker_order_id=None,
                        instrument_id=i.instrument_id, symbol=i.symbol, side=side,
                        quantity=1, order_type=kind, limit_price=None, stop_price=stop,
                        timestamp=AT, strategy="fixture", signal_id=None, risk_decision_id=None,
                        status=OrderStatus.SUBMITTED, trade_intent=intent)


def test_broker_rechecks_opening_quota_on_pending_trigger_and_allows_exit():
    first, second = instrument("TEST"), instrument("TESTTWO")
    p = PortfolioManager("INR", 100_000, timezone="Asia/Kolkata")
    now = [AT]
    b = PaperBroker(p, {i.instrument_id: i for i in (first, second)}, clock=lambda: now[0],
                    max_opening_trades_per_day=1)
    b.connect()
    for i in (first, second):
        b.update_price(i.instrument_id, 100, AT)
    waiting = b.submit_order(order(second, "waiting", OrderSide.BUY, TradeIntent.BUY,
                                   kind=OrderType.STOP, stop=101))
    b.submit_order(order(first, "first", OrderSide.BUY, TradeIntent.BUY))
    with pytest.raises(BrokerRejected, match="MAX_TRADES_PER_DAY_EXCEEDED"):
        b.submit_order(order(second, "too-many", OrderSide.BUY, TradeIntent.BUY))
    now[0] += timedelta(seconds=1)
    b.update_price(second.instrument_id, 101, now[0])
    assert b.order_status(waiting).status is OrderStatus.REJECTED
    b.update_price(first.instrument_id, 100, now[0])
    exit_id = b.submit_order(order(first, "exit", OrderSide.SELL, TradeIntent.SELL_TO_CLOSE))
    assert b.order_status(exit_id).status is OrderStatus.FILLED
    assert p.opening_trade_count(now[0]) == 1
    assert not p.positions()


def test_cumulative_limit_skips_execution_cycle_but_keeps_progressive_research():
    research_run = {
        "status": "COMPLETE", "run_id": "research",
        "payload": {"shortlist": {"status": "RESEARCH_COMPLETE", "candidates": [{"instrument_id": "XNSE:TEST"}]}},
        "candidates": [{"instrument_id": "XNSE:TEST", "stage": "STRATEGY_SELECTED"}],
    }
    research = SimpleNamespace(get_run_by_idempotency_key=Mock(return_value=None),
                               run=Mock(return_value=research_run))
    cycles = SimpleNamespace(research=research, run=Mock())
    positions = SimpleNamespace(trading=SimpleNamespace(mode=TradingMode.PAPER))
    gate = SimpleNamespace(halted=False, blocked_reason=lambda: None)
    loop = PaperTradingLoop(cycles=cycles, positions=positions, gate=gate, markets=default_markets(),
                            settings=PaperLoopSettings(universe_id="IN_NIFTY50", market="IN"), clock=lambda: AT)
    loop.progressive_india_research = True
    loop.entry_account_check = lambda: "PAPER_CUMULATIVE_LOSS_LIMIT_REACHED"
    result = loop._progressive_india_tick(AT, {})
    research.run.assert_called_once()
    cycles.run.assert_not_called()
    assert result["action"] == "RESEARCH_ONLY"
    assert result["reason"] == "PAPER_CUMULATIVE_LOSS_LIMIT_REACHED"

