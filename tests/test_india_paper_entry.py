from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pandas as pd

from stockmarket.core.brokers import PaperBroker
from stockmarket.core.data.provider import DataUnavailable
from stockmarket.core.data.mock import MockProvider
from stockmarket.core.india_paper_entry import IndiaPaperEntryCheck
from stockmarket.core.markets import default_markets
from stockmarket.core.models import AssetClass, OrderSide, OrderStatus, OrderType, TradeIntent
from stockmarket.core.order_management import ManagedOrder, OrderManager
from stockmarket.core.portfolio import PortfolioManager


@pytest.mark.parametrize("case,trigger,elapsed,reason", [
    ("valid", 100.05, 1, None),
    ("invalid", 100.05, 1, "PENDING_ENTRY_STRATEGY_INVALIDATED"),
    ("valid", 99, 15, "PENDING_ENTRY_EXPIRED"),
    ("valid", 101, 1, "PENDING_ENTRY_PRICE_OUTSIDE_PROTECTION"),
    ("valid", 100.55, 1, "PENDING_ENTRY_NOT_PROFITABLE"),
    ("unavailable", 100.05, 1, "PENDING_ENTRY_STRATEGY_DATA_UNAVAILABLE"),
    ("net_ratio", 100.05, 1, "PENDING_ENTRY_NET_REWARD_RISK_TOO_LOW"),
    ("budget", 100.05, 1, "PENDING_ENTRY_DAILY_LOSS_BUDGET_EXCEEDED"),
])
def test_india_resting_buy_revalidation(case, trigger, elapsed, reason):
    now = [datetime(2026, 12, 2, 5, tzinfo=timezone.utc)]
    market = default_markets().get("IN")
    inst = market.instrument("TEST", mic="XNSE", asset_class=AssetClass.EQUITY, tick_size=.05)
    instruments = {inst.instrument_id: inst}
    signal_id = uuid4()
    audit = []
    original = dict(signal_id=str(signal_id), instrument_id=inst.instrument_id,
                    symbol=inst.symbol, strategy="orb_vwap",
                    side="BUY", timestamp=now[0].isoformat(), confidence=.5,
                    payload={"entry_price": 100., "take_profit": 100.8, "stop_loss": 99.6,
                             "intent": "BUY"})
    store = SimpleNamespace(signals=SimpleNamespace(get=lambda _: original),
                            audit=SimpleNamespace(append=lambda *args, **_: audit.append(args[-1])))
    strategy = SimpleNamespace(config=SimpleNamespace(interval="5m", volume_ma_window=20),
                               evaluate=lambda *_, **__: SimpleNamespace(
                                   intent=TradeIntent.BUY if case != "invalid" else TradeIntent.NO_TRADE,
                                   entry_price=100.))

    def get_data(*_):
        if case == "unavailable":
            raise DataUnavailable("offline fixture")
        return pd.DataFrame({"close": [100.]}, index=[now[0] - timedelta(minutes=5)])

    guard = IndiaPaperEntryCheck(
        store=store, signals=SimpleNamespace(strategies={"orb_vwap": strategy},
                                            sessions={"IN": SimpleNamespace(
                                                timezone="Asia/Kolkata", entry_cutoff=time(15))}),
        provider=SimpleNamespace(get_ohlcv=get_data), instruments=instruments,
        markets=SimpleNamespace(is_regular_session=lambda *_: True, get=lambda _: market),
        clock=lambda: now[0], validity=timedelta(minutes=15), flatten_minutes=10, slippage_bps=20,
        minimum_net_reward_risk=1.0 if case == "net_ratio" else 0.0,
        remaining_daily_loss=(lambda _: 1.0) if case == "budget" else None)
    portfolio = PortfolioManager("INR", 20000)
    broker = PaperBroker(portfolio, instruments, clock=lambda: now[0], slippage_bps=20)
    broker.pending_entry_check = guard
    broker.connect()
    broker.update_price(inst.instrument_id, 99, now[0])
    order = ManagedOrder("entry", None, inst.instrument_id, inst.symbol, OrderSide.BUY, 20,
                         OrderType.STOP, None, 100., now[0], "orb_vwap", signal_id, None,
                         OrderStatus.SUBMITTED, trade_intent=TradeIntent.BUY)
    order_id = broker.submit_order(order)
    assert broker.order_status(order_id).status is OrderStatus.ACCEPTED
    manager = OrderManager(broker, clock=lambda: now[0], reconcile_paper_entry_cancellations=True)
    manager.restore(replace(order, broker_order_id=order_id, status=OrderStatus.ACCEPTED))
    now[0] += timedelta(minutes=elapsed)
    broker.update_price(inst.instrument_id, trigger, now[0])
    result = broker.order_status(order_id)
    assert result.status is (OrderStatus.CANCELLED if reason else OrderStatus.FILLED)
    assert result.error == reason
    synced = manager.sync(order.client_order_id)
    assert synced.status is result.status
    assert synced.error == reason
    assert manager.sync(order.client_order_id) == synced
    assert manager.open_orders() == ()
    assert len(portfolio.fills) == (0 if reason else 1)
    assert audit[-1]["reason"] == (reason or "PENDING_ENTRY_REVALIDATED")


def test_synthetic_techm_gap_only_exists_in_dedicated_stress_feed():
    inst = default_markets().get("IN").instrument(
        "TECHM", mic="XNSE", asset_class=AssetClass.EQUITY, tick_size=0.05)
    at = datetime(2026, 12, 4, 7, 50, tzinfo=timezone.utc)
    moves = {}
    for stress in (False, True):
        clock = [at]
        feed = MockProvider({inst.instrument_id: inst}, clock=lambda: clock[0],
                            synthetic_india=True, india_stop_gap_stress=stress)
        before = feed.get_quote(inst).price
        clock[0] += timedelta(minutes=1)
        moves[stress] = feed.get_quote(inst).price - before
    assert moves[True] == pytest.approx(-50.2)
    assert abs(moves[False]) < 10
