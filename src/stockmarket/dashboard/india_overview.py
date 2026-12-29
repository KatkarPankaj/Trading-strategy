"""Shared read-only Trading Overview for paper workers."""

from collections import Counter
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, time, timedelta
from html import escape
import json
import logging
import os
from pathlib import Path
import sqlite3
from time import sleep
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

from .client import ApiClient, ApiError
from ..core.ai.relative_plan import WATCH_DATA_REASONS
from ..core.ai.market_audit_learning import GUIDANCE, paper_close_learning

_IST = ZoneInfo("Asia/Kolkata")
_ET = ZoneInfo("America/New_York")
_US_DATA = Path("outputs/us-synthetic-parity-2026-12-02")
_MARKET = ContextVar("trading_overview_market", default="IN")
_LOG = logging.getLogger(__name__)
_OPEN = {"NEW", "VALIDATED", "SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED", "CANCEL_PENDING"}


def is_india_experimental(health: dict | None) -> bool:
    health = health or {}
    worker = health.get("paper_worker") or {}
    return (health.get("trading_mode") == "PAPER"
            and worker.get("execution_market") == "IN"
            and any(row.get("validation_scope") == "SYNTHETIC_PAPER_ONLY"
                    for row in worker.get("india", [])))


def is_india_actual_paper(health: dict | None) -> bool:
    health = health or {}
    return (health.get("trading_mode") == "PAPER"
            and (health.get("paper_worker") or {}).get("execution_market") == "IN"
            and health.get("upstox_market_data") is True)


def is_us_experimental(health: dict | None) -> bool:
    health = health or {}
    worker = health.get("paper_worker") or {}
    provider = (health.get("checks") or {}).get("market_data_provider", {}).get("detail", "")
    return (health.get("trading_mode") == "PAPER" and worker.get("execution_market") == "US"
            and provider.startswith("mock "))


def is_us_actual_paper(health: dict | None) -> bool:
    health = health or {}
    worker = health.get("paper_worker") or {}
    capacity = health.get("monitoring_capacity") or {}
    return (health.get("trading_mode") == "PAPER" and worker.get("execution_market") == "US"
            and capacity.get("data_kind") in {"ACTUAL_MARKET_ONE_MINUTE_BAR", "ACTUAL_MARKET_BID_ASK"})


def _zone():
    return _ET if _MARKET.get() == "US" else _IST


def _mapping(value) -> dict:
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def _stamp(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(_zone()) if stamp.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def _time(value) -> str:
    stamp = _stamp(value) if isinstance(value, str) else value
    return stamp.astimezone(_zone()).strftime("%d %b · %H:%M:%S %Z") if stamp else "Unavailable"


def _money(value, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    sign = "−" if value < 0 else "+" if signed and value > 0 else ""
    currency = "$" if _MARKET.get() == "US" else "₹"
    return f"{sign}{currency}{abs(value):,.2f}"


def _tone(value) -> str:
    return "gain" if value is not None and value > 0 else "loss" if value is not None and value < 0 else ""


def _metrics(items: list[tuple]) -> None:
    def tile(label, value, tone=""):
        return (f'<div class="in-tile"><span>{escape(label)}</span>'
                f'<strong class="{tone}">{escape(str(value))}</strong></div>')

    st.markdown('<div class="in-grid">' + "".join(tile(*item) for item in items) + "</div>",
                unsafe_allow_html=True)


def _badge(label, detail, tone=""):
    st.markdown(
        f'<div class="in-cardhead"><strong>{escape(label)}</strong>'
        f'<span class="in-badge {tone}">{escape(detail)}</span></div>',
        unsafe_allow_html=True,
    )


def _source_links(sources):
    links = []
    for source in sources or []:
        url = source.get("url")
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme in {"https", "http"} and parsed.hostname:
            links.append(f'<a href="{escape(url, quote=True)}" target="_blank" '
                         f'rel="noopener noreferrer">{escape(parsed.hostname)}</a>')
    if links:
        st.markdown("Sources · " + " · ".join(links), unsafe_allow_html=True)


class _LedgerSnapshotMismatch(ValueError):
    pass


def _read_ledger(path, orders, holding_ids, research_ids, day, *, actual=False, ai_led=False):
    """Read one SQLite snapshot. The dashboard never writes or opens a worker database by default."""
    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        market = _MARKET.get()
        binding = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' "
                             "ORDER BY seq DESC LIMIT 1").fetchone()
        expected_binding = ({"market": "US", "base_currency": "USD", "data_scope": "US_SYNTHETIC"}
                            if market == "US" else {"market": "IN", "base_currency": "INR"})
        if actual:
            expected_binding["data_scope"] = (
                "US_REAL_MARKET_TWELVEDATA" if market == "US" else "IN_REAL_MARKET_UPSTOX")
            if ai_led:
                expected_binding["data_scope"] += "_AI_LED"
                if os.environ.get("INDIA_DIRECT_PAPER_DECISIONS") == "true":
                    expected_binding["data_scope"] += "_DIRECT_EXPERIMENT"
                if os.environ.get("INDIA_CONDITIONAL_WATCH") == "true":
                    expected_binding["data_scope"] += "_WATCH_V2"
        if not binding or any(_mapping(binding[0]).get(key) != value for key, value in expected_binding.items()):
            raise _LedgerSnapshotMismatch("The simulator ledger market or currency could not be verified")
        if any(not db.execute("SELECT 1 FROM autonomous_research_runs WHERE run_id=?", (run_id,)).fetchone()
               for run_id in research_ids):
            raise _LedgerSnapshotMismatch("Simulator research run IDs do not match the API")
        ledger_orders = {row["client_order_id"]: row for row in db.execute(
            "SELECT client_order_id, status, broker_order_id FROM orders")}
        if set(ledger_orders) != {row["client_order_id"] for row in orders}:
            raise _LedgerSnapshotMismatch("The paper order ledger and API order IDs differ")
        broker = {row["client_order_id"]: dict(row) for row in db.execute(
            "SELECT client_order_id, status, error FROM paper_execution_orders")}
        # The order manager records rejected submissions even when the simulator never accepts them.
        expected = {order_id for order_id, row in ledger_orders.items()
                    if row["status"] != "REJECTED" or row["broker_order_id"] is not None}
        if not expected <= broker.keys() or not broker.keys() <= ledger_orders.keys():
            raise _LedgerSnapshotMismatch("The simulator ledger and paper orders cannot be reconciled")
        proposals = {row["order_key"]: _mapping(row["payload"]) for row in db.execute(
            "SELECT COALESCE(s.client_order_id, p.proposal_id) AS order_key, p.payload "
            "FROM trade_proposals p LEFT JOIN proposal_submissions s ON s.proposal_id = p.proposal_id")}
        tag = "US" if market == "US" else "INDIA"
        shadow = db.execute(
            "SELECT payload FROM audit_log WHERE entity_id = ? AND action = ? "
            "ORDER BY seq DESC LIMIT 1", (f"{tag.lower()}-synthetic-shadow-{day}", f"{tag}_SHADOW_SAMPLE")).fetchone()
        marks = {symbol: row["last"] for symbol, row in
                 (_mapping(shadow["payload"]).get("rows", {}) if shadow else {}).items()}
        evaluations = {}
        for order_id in holding_ids:
            row = db.execute(
                "SELECT status, quote_timestamp, payload FROM position_exit_evaluations "
                "WHERE entry_client_order_id = ? ORDER BY created_at DESC LIMIT 1", (order_id,)).fetchone()
            if row:
                evaluations[order_id] = {**dict(row), **_mapping(row["payload"])}
        pending_research = {}
        for order in orders:
            if not _is_entry_to_display(order, broker.get(order["client_order_id"], {}), day):
                continue
            proposal = proposals.get(order["client_order_id"], {})
            run = db.execute("SELECT payload FROM autonomous_research_runs WHERE run_id = ?",
                             (proposal.get("run_id"),)).fetchone()
            shortlist = (_mapping(run["payload"]).get("shortlist") or {}) if run else {}
            candidate = next((row for row in shortlist.get("candidates", [])
                              if row["instrument_id"] == order["instrument_id"]), None)
            if candidate:
                pending_research[order["client_order_id"]] = candidate
        candidates = {}
        research_runs = {}
        for research_id in research_ids:
            run = db.execute("SELECT payload FROM autonomous_research_runs WHERE run_id = ?",
                             (research_id,)).fetchone()
            if run:
                research_runs[research_id] = _mapping(run["payload"])
            cycle = db.execute(
                "SELECT run_id FROM autonomous_paper_cycles "
                "WHERE json_extract(payload, '$.research_run_id') = ? "
                "AND status = 'COMPLETE' ORDER BY created_at DESC LIMIT 1", (research_id,)).fetchone()
            if cycle:
                for row in db.execute(
                    "SELECT candidate_id, status, payload FROM autonomous_paper_cycle_candidates "
                    "WHERE run_id = ?", (cycle["run_id"],)):
                    candidates[research_id, row["candidate_id"]] = {
                        **_mapping(row["payload"]), "ledger_status": row["status"]}
            for row in db.execute(
                "SELECT candidate_id, payload FROM generated_strategy_signals WHERE run_id = ? "
                "AND status = 'SIGNAL_GENERATED' ORDER BY evaluation_as_of DESC", (research_id,)
            ):
                payload = _mapping(row["payload"])
                if not payload.get("research_only"):
                    candidates.setdefault((research_id, row["candidate_id"]), {}).setdefault("signal", payload)
        previous_batch = db.execute(
            "SELECT created_at, payload FROM autonomous_research_runs "
            "WHERE status IN ('COMPLETE', 'PARTIAL') "
            "AND json_extract(payload, '$.shortlist.status') = 'RESEARCH_COMPLETE' "
            "ORDER BY created_at DESC LIMIT 1").fetchone()
        start = datetime.combine(datetime.fromisoformat(day).date(), time(), _zone())
        utc = ZoneInfo("UTC")
        fees_today = db.execute("SELECT COALESCE(SUM(fee), 0) FROM fills WHERE timestamp>=? AND timestamp<?",
                                (start.astimezone(utc).isoformat(),
                                 (start + timedelta(days=1)).astimezone(utc).isoformat())).fetchone()[0]
        outcomes = [json.loads(row["payload"]) for row in db.execute(
            "SELECT payload FROM paper_outcomes ORDER BY closed_at DESC, outcome_id LIMIT 1000")]
        learning = db.execute(
            "SELECT action,payload FROM audit_log WHERE action IN (?,?) ORDER BY seq DESC LIMIT 1",
            (f"{tag}_SHADOW_SUMMARY", f"{tag}_SHADOW_LEARNING_SUPERSEDED")).fetchone()
        previous_learning = (_mapping(learning["payload"]) if learning and
                             learning["action"] == f"{tag}_SHADOW_SUMMARY" else None)
    return (broker, proposals, marks, evaluations, candidates, pending_research,
            previous_batch, fees_today, outcomes, research_runs, previous_learning)


def _next_round(now, market, loop):
    research_only = (loop.get("research_runs_with_entries_paused") is True
                     or loop.get("entry_pause_reason") in {
                         "PAPER_CUMULATIVE_LOSS_LIMIT_REACHED", "DIRECT_EXPERIMENT_ACCEPTANCE_PENDING",
                     })
    if (loop.get("state") != "RUNNING" or not (loop.get("entries_enabled") or research_only)
            or market.get("session") != "REGULAR"):
        return None
    try:
        opening = datetime.combine(now.date(), time.fromisoformat(market["regular_open"]), _zone())
        opening += timedelta(minutes=loop.get("research_offset_minutes", 0))
        closing = datetime.combine(now.date(), time.fromisoformat(market["regular_close"]), _zone())
        cadence = timedelta(minutes=loop["interval_minutes"])
        flatten = closing - timedelta(minutes=loop["eod_flatten_minutes"])
        next_round = opening + ((now - opening) // cadence + 1) * cadence
        return next_round if now < next_round < flatten else None
    except (ValueError, TypeError, KeyError, ZeroDivisionError):
        return None


def _account_metrics(portfolio, positions, orders, proposals, today, ledger_ready):
    equity = portfolio.get("equity")
    realized = portfolio.get("realized_pnl")
    unrealized = portfolio.get("unrealized_pnl")
    fees = portfolio.get("fees")
    overall = realized + unrealized - fees if None not in (realized, unrealized, fees) else None
    capital = equity - overall if equity is not None and overall is not None else None
    invested = (sum(row["average_entry_price"] * row["quantity"] for row in positions)
                if positions is not None else None)
    reserved = None
    if ledger_ready:
        pending = [row for row in orders if row["status"] in _OPEN and row.get("side") == "BUY"]
        prices = [row.get("limit_price") or row.get("stop_price")
                  or proposals.get(row["client_order_id"], {}).get("entry_price") for row in pending]
        if all(price is not None for price in prices):
            reserved = sum(price * (row["quantity"] - row["filled_quantity"])
                           for price, row in zip(prices, pending))
            submitted_signals = {row["signal_id"] for row in orders if row.get("signal_id")}
            reserved += sum(row.get("required_cash", row.get("position_exposure", 0))
                            for row in proposals.values()
                            if row.get("signal_id") and row["signal_id"] not in submitted_signals)
    available = (max(0, portfolio["cash_base"] - reserved)
                 if reserved is not None and portfolio.get("cash_base") is not None else None)
    allocation = _mapping(portfolio.get("capital_allocation"))
    allocation_metrics = []
    if allocation:
        capital = allocation["allocated_investment_capital_inr"]
        available = allocation.get("available_cash_inr")
        reserved = allocation.get("reserved_cash_inr")
        allocation_metrics = [
            ("Trading budget", _money(allocation["trading_budget_inr"])),
            ("Cash reserve", _money(allocation["cash_reserve_inr"])),
            ("Max concurrent positions", str(allocation["maximum_concurrent_positions"])),
            ("Per-trade limit", _money(allocation["maximum_investment_per_trade_inr"])),
        ]
    return [
        ("Starting capital", _money(capital)), *allocation_metrics, ("Actual invested", _money(invested)),
        ("Cash balance", _money(portfolio.get("cash_base"))),
        ("Available cash", _money(available)), ("Reserved cash", _money(reserved)),
        ("Current portfolio value", _money(equity)), ("Today's realized net P&L", _money(today, signed=True), _tone(today)),
        ("Unrealized P&L", _money(unrealized, signed=True), _tone(unrealized)),
        ("Overall net P&L", _money(overall, signed=True), _tone(overall)),
        ("Overall return", f"{overall / capital:+.2%}" if capital else "—", _tone(overall)),
    ]


def _stock(instrument_id, instruments):
    info = instruments.get(instrument_id, {})
    symbol = info.get("symbol") or instrument_id.rsplit(":", 1)[-1]
    name = _mapping(info.get("payload")).get("name")
    return f"{name} · {symbol}" if name and name != symbol else symbol


def _strategy_label(name):
    return {
        "orb_vwap": "ORB/VWAP breakout",
        "india_momentum": "Momentum",
        "india_trend_pullback": "Trend pullback",
        "india_range_reversion": "Range mean reversion",
        "us_momentum": "Momentum",
        "us_trend_pullback": "Trend pullback",
        "us_range_reversion": "Range mean reversion",
    }.get(name, name or "Awaiting setup")


def _selected_strategy(decision):
    generation = decision.get("signal") or {}
    signal = generation.get("signal") or {}
    trace = decision.get("decision_trace") or {}
    if (signal.get("intent") or (trace.get("signal_result") or {}).get("intent")) in {"BUY", "SHORT_SELL"}:
        return signal.get("strategy") or trace.get("strategy")
    return None


def _is_entry_to_display(order, simulator, day):
    stamp = _stamp(order.get("timestamp"))
    effective = simulator.get("status", order["status"])
    return (_is_holding_entry(order, False) or _is_holding_entry(order, True)) and (
        effective in _OPEN or effective == "CANCELLED" and stamp is not None
        and stamp.date().isoformat() == day)


def _holdings(positions, orders, proposals, evaluations, instruments, monitor, exit_at, *, actual=False):
    st.subheader("Current holding positions")
    if positions is None:
        st.caption("Position data unavailable.")
    elif not positions:
        st.caption("No open simulated positions.")
    for row in positions or []:
        instrument = row["instrument_id"]
        short = row.get("side") == "SHORT"
        entry = next((item for item in reversed(orders) if item["instrument_id"] == instrument
                      and _is_holding_entry(item, short) and item["filled_quantity"] > 0), {})
        order_id = entry.get("client_order_id")
        proposal, check = proposals.get(order_id, {}), evaluations.get(order_id, {})
        stop = check.get("stop_price") or proposal.get("stop_price")
        target = check.get("target_price") or proposal.get("target_price")
        mark, entry_price, size = row["last_price"], row["average_entry_price"], row["quantity"]
        invested, pnl = entry_price * size, row["unrealized_pnl"]
        with st.container(border=True):
            _badge(_stock(instrument, instruments), "Open short" if short else "Open long")
            _metrics([
                ("Strategy", _strategy_label(proposal.get("strategy") or entry.get("strategy"))),
                ("Quantity", size), ("Short sale price" if short else "Buy price", _money(entry_price)),
                ("Entry time", _time(row["opened_at"])),
                ("Portfolio mark" if actual else "Synthetic mark", _money(mark)), ("Invested", _money(invested)),
                ("Target cover" if short else "Target sell", _money(target)), ("Stop-loss", _money(stop)),
                ("Open P&L", f"{_money(pnl, signed=True)} ({pnl / invested:+.2%})" if invested else "—", _tone(pnl)),
                ("Session flatten deadline", _time(exit_at)),
            ])
            if stop is not None and target is not None and (target < stop if short else stop < target) and mark is not None:
                ratio = min(1.0, max(0.0, (mark - stop) / (target - stop)))
                st.progress(ratio, text=f"Stop {_money(stop)}  ·  Mark {_money(mark)}  ·  Target {_money(target)}")
            state = monitor.get("state", "Unavailable")
            last_check = check.get("status")
            policy = check.get("profit_exit_policy") or {}
            if policy:
                stop_modes = {"INITIAL_STOP": "Initial stop", "BREAKEVEN_STOP": "Breakeven stop",
                              "TRAILING_STOP": "Trailing stop"}
                fraction = policy["partial_fraction"]
                st.caption(f"Profit exits · Target {_money(policy['target'])} | "
                           f"{stop_modes[policy['stop_mode']]} {_money(policy['active_stop'])} | "
                           f"Partial booking {'off' if not fraction else f'{fraction:.0%}'}")
            elif proposal.get("strategy") == "ai_plan" and target is None:
                st.caption("Profit exits · No target recorded for this entry")
            st.caption(f"Protective monitor · {state}"
                       + (f" | Position check · {last_check} at {_time(check.get('quote_timestamp'))}"
                          if last_check else " | Position check unavailable"))


def _is_holding_entry(order, short):
    intent = order.get("trade_intent")
    if short:
        return intent == "SHORT_SELL"
    return intent == "BUY" or (intent is None and order["side"] == "BUY")


def _opportunities(ranked, decision_rows, pending, proposals, pending_research, marks, instruments,
                   session_open, data_ready, *, actual=False):
    st.subheader("Upcoming buy opportunities")
    orders = {}
    for instrument, order, state in reversed(pending):
        effective = state.get("status", order["status"])
        if instrument not in orders or effective in _OPEN and orders[instrument][1].get(
                "status", orders[instrument][0]["status"]) not in _OPEN:
            orders[instrument] = order, state
    symbols = {instrument: ranked.get(instrument, ({}, {})) for instrument in orders}
    symbols.update(ranked)
    if not symbols:
        st.caption("No ranked candidates or pending paper entries in the current round.")
    for instrument, (research, _) in symbols.items():
        order, state = orders.get(instrument, ({}, {}))
        research = pending_research.get(order.get("client_order_id"), research)
        decision = decision_rows.get(instrument, {})
        generation = decision.get("signal") or {}
        signal = generation.get("signal") or {}
        proposal = proposals.get(order.get("client_order_id")) or (
            (decision.get("risk") or {}).get("trade_proposal") or {})
        trace = decision.get("decision_trace") or {}
        effective = state.get("status", order.get("status"))
        if effective == "CANCELLED":
            status = "Expired"
        elif effective in _OPEN:
            status = "Pending Order"
        elif order:
            status = "Unverified" if not data_ready or not state else state["status"].replace("_", " ").title()
        elif research.get("plan") and (expiry := _stamp(research.get("expires_at"))) and expiry <= datetime.now(_zone()):
            status = "Expired"
        elif (watch := research.get("local_watch")):
            status = watch["status"].title()
        elif research.get("relative_validation") == "AI_WAIT":
            status = "Waiting"
        elif research.get("relative_validation"):
            status = "Rejected"
        elif research.get("plan") and trace.get("final_status") in {"REJECTED", "FAILED"}:
            status = "Rejected"
        elif session_open is False:
            status = "Expired"
        elif trace.get("rejection_code") == "NO_CONFIRMED_BREAKOUT":
            status = "Waiting for breakout"
        else:
            status = "Waiting"
        sample = marks.get(instrument, {})
        observed = generation.get("provenance") or {}
        price = sample.get("price", observed.get("evaluation_price"))
        price_at = sample.get("timestamp", observed.get("data_timestamp"))
        trigger = order.get("stop_price") or order.get("limit_price") or (
            proposal.get("entry_trigger_price") or signal.get("entry_price"))
        qty = order.get("quantity") or proposal.get("quantity")
        target = proposal.get("target_price") or signal.get("take_profit")
        stop = proposal.get("stop_price") or signal.get("stop_loss")
        intent = order.get("trade_intent") or proposal.get("intent") or signal.get("intent")
        short = intent == "SHORT_SELL" or (not intent and research.get("direction") == "SHORT")
        distance = (trigger - price) / price if price and trigger is not None else None
        badge = "🟠 " if status.startswith("Waiting") or status == "Pending Order" else ""
        head = f"{badge}{_stock(instrument, instruments)} · {status}"
        with st.expander(head, expanded=status == "Pending Order"):
            if research.get("rationale"):
                st.text(research["rationale"])
                _source_links(research.get("sources"))
            if research.get("decision") and not research.get("entry_condition"):
                st.write({"AI decision": research["decision"],
                          "Local validation": research.get("relative_validation")})
            if research.get("entry_condition"):
                watch = research.get("local_watch") or {}
                st.write({"AI decision": research.get("decision"), "Entry condition": research["entry_condition"],
                          "Target %": research.get("target_pct"), "Stop %": research.get("stop_pct"),
                          "Local validation": watch.get("reason", research.get("relative_validation")),
                          "Completed candle close": _money(watch.get("completed_close"))})
                if costs := watch.get("economics"):
                    st.write({"Shadow quantity": watch.get("quantity"), "Estimated net profit": _money(costs["net_pnl"]),
                              "Stressed net loss": _money(costs["stressed_net_stop_loss"]),
                              "Stressed reward-to-risk": round(costs["stressed_net_reward_risk"], 2)})
            if plan := research.get("plan"):
                if price_evidence := research.get("public_price_evidence"):
                    st.caption(f"Public reference price · {_money(research.get('public_price'))} · "
                               f"{_time(price_evidence.get('observed_at'))}")
                st.write({
                    "Planned entry": [_money(plan.get("entry_low")), _money(plan.get("entry_high"))],
                    "Worst executable price": _money(plan.get("worst_executable_entry")),
                    "Target": _money(plan.get("target")), "Stop": _money(plan.get("stop")),
                    "Expected holding minutes": plan.get("holding_minutes"),
                    "Expires": _time(plan.get("expires_at")),
                    "Confirmations": plan.get("confirmations"), "Invalidation": plan.get("invalidation"),
                })
            metrics = [("Upstox quote" if sample else "Strategy observation", _money(price))] if actual else [
                ("Last synthetic observation", _money(price))]
            metrics.append(("Strategy", _strategy_label(
                order.get("strategy") or proposal.get("strategy") or _selected_strategy(decision))))
            if trigger is not None:
                metrics.append(("Short entry trigger" if short else "Buy trigger", _money(trigger)))
            if qty is not None:
                metrics.append(("Proposed quantity", qty))
                if trigger is not None:
                    metrics.append(("Proposed investment", _money(trigger * qty)))
            if target is not None:
                metrics.append(("Target cover" if short else "Target sell", _money(target)))
            if stop is not None:
                metrics.append(("Stop-loss", _money(stop)))
            if distance is not None:
                metrics.append(("Trigger vs. mark", f"{distance:+.2%}"))
            _metrics(metrics)
            if trigger is None and status in {"Waiting", "Waiting for breakout"}:
                st.caption("Trade levels appear when the strategy confirms an entry. Quantity and investment appear after proposal approval.")
            reason = state.get("error") or trace.get("reason")
            reason = WATCH_DATA_REASONS.get(reason, reason)
            st.caption(f"Observed {_time(price_at)}" + (f"  ·  {reason}" if reason else ""))


def _performance(completed, fees_today, now):
    st.subheader("Today's trading performance")
    if completed is None:
        st.caption("Completed-trade data unavailable.")
        return
    day = sorted(completed, key=lambda row: row["closed_at"])
    wins = sum(row["net_pnl"] > 0 for row in day)
    losses = sum(row["net_pnl"] < 0 for row in day)
    gross = sum(row["gross_pnl"] for row in day)
    net = sum(row["net_pnl"] for row in day)
    _metrics([
        ("Completed trades", len(day)), ("Winning trades", wins), ("Losing trades", losses),
        ("Win rate", f"{wins / len(day):.1%}" if day else "—"),
        ("Gross P&L", _money(gross, signed=True), _tone(gross)),
        ("Charges on closed trades", _money(sum(row["fees"] for row in day))),
        ("Net P&L", _money(net, signed=True), _tone(net)),
    ])
    if fees_today is not None:
        st.caption(f"All fees booked today · {_money(fees_today)}")
    if day:
        cumulative = pd.DataFrame({
            "Closed (ET)" if _MARKET.get() == "US" else "Closed (IST)":
                [_stamp(row["closed_at"]).replace(tzinfo=None) for row in day],
            "Cumulative realized net P&L (USD)" if _MARKET.get() == "US" else
                "Cumulative realized net P&L (INR)": pd.Series([row["net_pnl"] for row in day]).cumsum(),
        })
        x, y = cumulative.columns
        chart = alt.Chart(cumulative).mark_line(point=True, color="#16865e" if net >= 0 else "#bd3b47")
        st.altair_chart(chart.encode(x=f"{x}:T", y=f"{y}:Q",
                                    tooltip=[alt.Tooltip(f"{x}:T", format="%H:%M:%S"),
                                             alt.Tooltip(f"{y}:Q", format="+,.2f")]),
                        width="stretch")
    else:
        st.caption("The cumulative P&L chart appears after the first position closes.")


def _research_view(ranked, decisions, loop, market, now, previous_batch, latest_shortlist=None):
    st.subheader("AI research activity")
    research = loop.get("research") or {}
    last_at = research.get("at")
    ranked_count = len(ranked) if research else "Unavailable"
    showing_previous_batch = not last_at and previous_batch is not None
    if showing_previous_batch:
        last_at = previous_batch["created_at"]
        shortlist = _mapping(previous_batch["payload"]).get("shortlist") or {}
        ranked_count = len(shortlist.get("candidates", []))
    next_round = _next_round(now, market, loop)
    if next_round is not None:
        next_round_label = _time(next_round)
    elif market.get("session") and market.get("session") != "REGULAR":
        next_round_label = "Outside regular session"
    elif loop.get("entry_pause_reason") or loop.get("operator_entries_enabled") is False:
        next_round_label = "Paused"
    elif loop.get("state") == "RUNNING" and market.get("session") == "REGULAR" and loop.get("entries_enabled"):
        next_round_label = "No further rounds this session"
    else:
        next_round_label = "Unavailable"
    _metrics([
        ("Last research batch", _time(last_at)),
        ("Next scheduled round", next_round_label),
        ("Latest ranked stocks", ranked_count),
    ])
    if loop.get("entry_pause_reason"):
        st.caption("Paper entry status · " + loop["entry_pause_reason"])
    provider = loop.get("shortlist_provider")
    if provider:
        st.caption(f"Active shortlist provider · {provider}")
    if latest_shortlist:
        status = latest_shortlist.get("status", "UNKNOWN")
        inputs = len(latest_shortlist.get("inputs") or latest_shortlist.get("researched_instrument_ids") or [])
        selected = len(latest_shortlist.get("candidates") or [])
        if (duration := latest_shortlist.get("duration_seconds")) is not None:
            st.caption(f"Latest batch · {latest_shortlist.get('provider', 'unknown')} · "
                       f"{status} · {duration:.1f}s · {selected} validated candidates")
        if (raw_count := latest_shortlist.get("raw_candidate_count")) is not None:
            st.caption(f"Research validation · {inputs} eligible stocks · {raw_count} returned · {selected} accepted")
            if rejected := latest_shortlist.get("rejected_candidates"):
                with st.expander("Shortlist validation rejections"):
                    st.dataframe(rejected, hide_index=True, use_container_width=True)
        if reasons := latest_shortlist.get("ai_no_trade_reasons"):
            st.caption("AI reported no trade · " + ", ".join(reason.replace("_", " ").lower() for reason in reasons))
        if shadow := latest_shortlist.get("hybrid_shadow"):
            st.info(f"Local AI shadow · {shadow['public_leads']} public leads · "
                    f"{shadow['plans_schema_valid']} structurally valid shadow plans · "
                    f"{len(shadow['skipped'])} missing local evidence · paper submission disabled for this batch")
            if shadow.get("status") == "LOCAL_AGENT_UNAVAILABLE_OR_INVALID":
                st.warning("Local Ollama was unavailable or returned invalid output.")
        elif status == "RESEARCH_COMPLETE" and inputs and not selected:
            st.info(f"Research completed with {inputs} eligible inputs and an empty validated shortlist.")
        elif status in {"AI_UNAVAILABLE", "AI_INVALID"} or latest_shortlist.get("reason"):
            st.warning(f"Research status {status} · {latest_shortlist.get('reason') or 'No further reason recorded'}")
        if latest_shortlist.get("data_gaps"):
            with st.expander("Research evidence gaps"):
                for gap in latest_shortlist["data_gaps"]:
                    st.write(gap)
    rows = []
    for instrument, (rank, run_id) in ranked.items():
        row = decisions.get((run_id, instrument), {})
        result = row.get("decision_trace") or {}
        result_signal = result.get("signal_result") or {}
        status = row.get("ledger_status")
        strategy = _selected_strategy(row)
        if status == "RESEARCH_REJECTED":
            reason = row.get("research_error")
        else:
            reason = result.get("reason")
        reason = reason or result_signal.get("reason") or rank.get("relative_validation")
        assessment = row.get("research_assessment") or {}
        rows.append({"Stock": instrument.rsplit(":", 1)[-1], "Rank in batch": rank.get("rank"),
                     "Research bias": rank.get("directional_bias") or rank.get("direction"),
                     "Recommended": rank.get("decision") or _strategy_label(assessment.get("recommended_strategy")),
                     "Strategy": "Direct AI" if rank.get("decision") and not rank.get("entry_condition")
                     else _strategy_label(strategy),
                     "Paper decision": result.get("final_status") or status,
                     "Reason": WATCH_DATA_REASONS.get(reason, reason)})
    if rows:
        approved = sum(row["Paper decision"] in {"SUBMITTED", "FILLED", "APPROVED"} for row in rows)
        barred = sum(row["Paper decision"] in {"REJECTED", "BLOCKED", "ERROR", "NO_TRADE"} for row in rows)
        st.caption(f"{approved} strategy-approved · {barred} rejected, blocked or no entry")
        st.dataframe(rows, hide_index=True, width="stretch")
        with st.expander("Ranked research and sources"):
            for instrument, (rank, _) in ranked.items():
                st.text(f"{instrument.rsplit(':', 1)[-1]} · {rank.get('rationale', '')}")
                _source_links(rank.get("sources"))
    elif showing_previous_batch:
        st.caption("Showing the last completed batch from the paper ledger.")
        if shortlist.get("candidates"):
            st.dataframe([
                {"Stock": row["instrument_id"].rsplit(":", 1)[-1], "Rank in batch": row.get("rank")}
                for row in shortlist["candidates"]
            ], hide_index=True, width="stretch")
    else:
        st.caption("No ranked research has been recorded for this round.")


def _ai_shadow_view(directory, day):
    if not directory:
        return
    st.subheader("AI trade review and shadow portfolios")
    root = Path(directory)
    us = _MARKET.get() == "US"
    tag = "us" if us else "india"
    audit_dir = Path(os.environ.get("US_PAPER_AUDIT_DIR", str(root / "market-audit")))
    report = audit_dir / f"comparison-{day}.json" if us else root / f"india-ai-shadow-comparison-{day}.json"
    archive = root / f"{tag}-ai-trade-review-{day}.jsonl"
    lifecycle = archive.with_suffix(".lifecycle.jsonl")
    try:
        summary = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
        if us and not summary and (audit_dir / "latest.json").is_file():
            latest = json.loads((audit_dir / "latest.json").read_text(encoding="utf-8"))
            if latest.get("market") == "US" and str(latest.get("cutoff", ""))[:10] == day:
                summary = latest
        if us and summary and (summary.get("market") != "US" or summary.get("currency") not in {"USD", None}):
            summary = {}
        reviews = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()] \
            if archive.is_file() else []
        transitions = {row["generation_id"]: row["state"] for row in
                       (json.loads(line) for line in lifecycle.read_text(encoding="utf-8").splitlines())} \
            if lifecycle.is_file() else {}
    except (OSError, ValueError, KeyError):
        st.caption("Shadow results are being refreshed.")
        return
    st.caption("Shadow decisions and portfolios are separate from the paper account.")
    for step in summary.get("workflow_replay", []):
        if step.get("generation_id"):
            transitions.setdefault(step["generation_id"], step.get("outcome"))
    unit = "usd" if us else "inr"
    labels = {"deterministic": "Deterministic", "ai_ranked": "AI ranking",
              "strategy_led_discovery_control": "Strategy-led control", "ai_led_discovery": "AI-led discovery",
              "ai_ranked_and_reviewed": "AI ranking and review"}
    if summary.get("portfolios"):
        st.dataframe([{
            "Shadow portfolio": labels.get(arm, arm), "Trades": row.get("trades", 0),
            "Net P&L": _money((row.get("realized_metrics") or {}).get(f"net_{unit}"), signed=True),
            "Expectancy": _money((row.get("realized_metrics") or {}).get(f"net_expectancy_{unit}"), signed=True),
            "Profit factor": (row.get("realized_metrics") or {}).get("profit_factor"),
            "Drawdown": _money((row.get("realized_metrics") or {}).get(f"realized_drawdown_{unit}")),
            "Open positions at end": row.get("open_at_end"),
        } for arm, row in summary["portfolios"].items()], hide_index=True, width="stretch")
        if summary.get("comparison_limit"):
            st.caption(summary["comparison_limit"])
        elif summary.get("status") == "AWAITING_OBSERVATIONS":
            st.caption("Portfolios are initialized. Performance will be calculated from recorded session quotes.")
    if reviews:
        rows = []
        for review in reversed(reviews):
            note = review.get("recommendation") or {}
            rows.append({
                "Stock": review["instrument_id"].rsplit(":", 1)[-1],
                "Decision": note.get("recommendation", review["status"]),
                "Lifecycle": transitions.get(review["generation_id"]) or review.get("risk_screen"),
                "Confidence": note.get("confidence"),
                "Reasoning": note.get("reasoning"),
                "Entry": note.get("entry"), "Target": note.get("target"), "Stop": note.get("stop"),
                "Available": _time(review.get("review_available_at")),
                "Expires": _time(review.get("expires_at")),
                "Evidence": (review.get("measurement") or "").replace("_", " ").lower(),
            })
        st.dataframe(rows, hide_index=True, width="stretch")
    else:
        st.caption("No AI trade reviews have been recorded for this session.")
    if discovery := summary.get("discovery_review_metrics"):
        st.write(discovery)


def _market_opportunity_audit(day, account_verified=True):
    st.subheader("Market Opportunity Audit")
    if not account_verified:
        st.caption("The audit archive is unavailable for this paper account.")
        return
    if _MARKET.get() == "US":
        root = Path(os.environ.get("US_PAPER_AUDIT_DIR", str(_US_DATA / "market-audit")))
        try:
            report = json.loads((root / "latest.json").read_text(encoding="utf-8"))
            if report.get("market") != "US" or (_stamp(report.get("cutoff")) or datetime.min).date().isoformat() != day:
                raise ValueError("Audit is outside this market session")
        except (OSError, ValueError, TypeError):
            st.caption("No US synthetic audit recorded for this session yet.")
            return
        st.caption(f"{_time(report['cutoff'])} · SYNTHETIC · {report['status'].replace('_', ' ')}")
        _metrics([("Recorded quotes", report.get("recorded_marks", "—")),
                  ("Matched batches", report.get("matched_batches", "—"))])
        portfolios = report.get("portfolios") or {}
        rows = [{
                "Portfolio": label.replace("_", " ").title(),
                "Net P&L": _money(metrics.get("net_usd"), signed=True),
                "Expectancy": _money(metrics.get("net_expectancy_usd"), signed=True),
                "Profit factor": metrics.get("profit_factor"),
                "Drawdown": _money(metrics.get("realized_drawdown_usd")),
            } for label, result in portfolios.items()
                if (metrics := result.get("realized_metrics"))]
        if rows:
            st.dataframe(rows, hide_index=True, width="stretch")
        else:
            st.caption("No realized shadow portfolio statistics were recorded for this audit.")
        st.download_button("Download market-close audit", json.dumps(report, indent=2),
                           file_name=f"us-market-audit-{day}.json", mime="application/json")
        return
    root = Path(os.environ.get("INDIA_MARKET_AUDIT_DIR", "outputs/india-market-audit"))
    summary = root / f"eod-{day}.txt"
    if summary.is_file():
        st.download_button("Download market-close audit", summary.read_bytes(),
                           file_name=summary.name, mime="text/plain")
    try:
        report = json.loads((root / "latest.json").read_text(encoding="utf-8"))
        if _stamp(report["cutoff"]).astimezone(_IST).date().isoformat() != day:
            raise ValueError("Prior session")
    except (OSError, ValueError, KeyError, AttributeError):
        st.caption("No completed audit for this session.")
        return
    market = report["real_market"]
    simulated = report["synthetic"]
    counterfactual = report["counterfactual"]
    st.caption(f"{_time(report['window_start'])}–{_time(report['cutoff'])} IST · "
               f"Nifty 200 coverage {market['coverage']['200']}/200 · "
               f"{report['status'].replace('_', ' ').title()}")
    cols = st.columns(3)
    cols[0].metric("Synthetic shortlisted stocks", simulated["counts"].get("unique_shortlisted", 0))
    cols[1].metric("Synthetic realized net P&L", _money(simulated["counts"].get("net_pnl", 0), signed=True))
    cols[2].metric("Illustrative missed net profit", _money(counterfactual["illustrative_net_inr"])
                   if report["status"] == "COMPLETE" else "Unavailable")
    st.caption(counterfactual["scope"])
    if allocation := report.get("price_allocation_shadow"):
        with st.expander("Price allocation shadow comparison"):
            st.caption(allocation["scope"])
            st.caption(f"Prior shortlist coverage {allocation['prospective_covered']}/"
                       f"{len(allocation['prospective_symbols'])}.")
            for label, key in (("Prospective prior shortlist", "prospective"),
                               ("Retrospective development sample", "retrospective")):
                st.markdown(f"**{label}**")
                st.dataframe([{"Model": model, **metrics}
                              for model, metrics in allocation[key]["models"].items()], hide_index=True)
    if counterfactual["profitable_examples"]:
        st.dataframe(counterfactual["profitable_examples"], hide_index=True)
    if reviewer := report.get("ai_trade_reviewer"):
        with st.expander("AI trade reviewer · synthetic shadow comparison"):
            baseline = reviewer["baseline"]
            shadow = reviewer["hypothetical_ai_gated"]
            st.caption(f"{baseline['closed_trades']} recorded closed trades · "
                       f"{shadow['closed_trades']} retained by the hypothetical gate · "
                       f"{reviewer['delayed_entries']} WAIT decisions at entry")
            st.dataframe([
                {"Portfolio": label, "Net": _money(stats["net_inr"], signed=True),
                 "Net expectancy": _money(stats["net_expectancy_inr"], signed=True),
                 "Profit factor": stats["profit_factor"],
                 "Realized drawdown": _money(stats["realized_drawdown_inr"])}
                for label, stats in (("Recorded strategy", baseline), ("AI-gated shadow", shadow))
            ], hide_index=True)
            st.caption(reviewer["scope"])
        with st.expander("AI-led discovery and strategy-led control"):
            replay = reviewer.get("independent_replay", {})
            if startup := reviewer.get("observer_startup"):
                st.caption(f"Observer startup {startup['status'].replace('_', ' ')}")
            portfolios = replay.get("portfolios", {})
            rows = []
            for key, label in (("strategy_led_discovery_control", "Strategy-led control"),
                               ("ai_led_discovery", "AI-led discovery")):
                if stats := portfolios.get(key, {}).get("realized_metrics"):
                    rows.append({"Portfolio": label, "Closes": stats["closed_trades"],
                                 "Net": _money(stats["net_inr"], signed=True),
                                 "Expectancy": _money(stats["net_expectancy_inr"], signed=True),
                                 "Profit factor": stats["profit_factor"],
                                 "Realized drawdown": _money(stats["realized_drawdown_inr"])})
            if rows:
                st.dataframe(rows, hide_index=True)
            else:
                st.caption(replay.get("status", "AWAITING_OBSERVATIONS").replace("_", " "))
            if review := replay.get("discovery_review_metrics"):
                st.write(f"{review['hypotheses_reviewed']}/{review['hypotheses']} hypotheses reviewed")
                st.json(review)
    watchlist = report.get("nifty200_shadow")
    if watchlist:
        comparison = report.get("shortlist_comparison", {})
        with st.expander("Nifty 200 research-only shadow"):
            st.caption(watchlist["status"].replace("_", " ").title())
            st.dataframe([{"Stock": row["symbol"], "Direction": row["direction"]}
                          for row in watchlist["candidates"]], hide_index=True)
            if comparison.get("status") == "SCORED":
                st.dataframe([
                    {"Universe": title, "Scored": comparison[arm]["scored"],
                     "Direction correct": comparison[arm]["correct_direction"],
                     "Modeled net": _money(comparison[arm]["closed_net_inr"], signed=True)}
                    for arm, title in (("nifty50", "Nifty 50"), ("nifty200", "Nifty 200"))
                ], hide_index=True)
            else:
                st.caption(comparison.get("status", "WAITING_FOR_ARCHIVED_SHORTLIST").replace("_", " ").title())
    with st.expander("Rejection reasons and AI learning"):
        for reason, count in sorted(simulated["rejections"].items(), key=lambda item: -item[1])[:12]:
            st.text(f"{reason} · {count}")
        for recommendation in report["learning"]["recommendations"]:
            st.write(recommendation)
        st.caption("Learning is advisory. Strategy changes require independent validation.")


def _strategy_performance(payload, *, actual=False):
    st.markdown("#### Cumulative strategy performance")
    if "by_strategy" not in payload:
        st.caption("Strategy totals become available after the worker rollout.")
        return
    metrics = {row["strategy_id"]: row for row in payload["by_strategy"]}
    names = list(dict.fromkeys([*payload.get("active_strategies", []), *metrics]))
    rows = []
    for name in names:
        row = metrics.get(name, {})
        win_rate, factor = row.get("win_rate"), row.get("profit_factor")
        rows.append({"Strategy": _strategy_label(name) if name else "Unattributed",
                     "Closed trades": row.get("trade_count", 0),
                     "Cumulative net P&L": _money(row.get("net_pnl", 0), signed=True),
                     "Win rate": f"{win_rate:.1%}" if win_rate is not None else "—",
                     "Profit factor": f"{factor:.2f}" if factor is not None else "—",
                     "Net expectancy per trade": _money(row.get("expectancy"), signed=True)})
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
    st.caption(("Actual-market paper fills" if actual else "Synthetic paper fills")
               + " after charges. Profit factor requires at least one losing trade.")


@st.fragment(run_every=10)
def trading_overview(client: ApiClient, market_code: str) -> None:
    token = _MARKET.set(market_code)
    try:
        _trading_overview(client)
    finally:
        _MARKET.reset(token)


def _trading_overview(client: ApiClient) -> None:
    market_code = _MARKET.get()
    us = market_code == "US"
    unavailable = []

    def get(path, **params):
        for attempt in range(2):
            try:
                return client.get(path, **params)
            except ApiError as exc:
                _LOG.warning("Trading Overview read failed: path=%s status=%s attempt=%s detail=%s",
                             path, exc.status, attempt + 1,
                             type(exc.__cause__).__name__ if exc.__cause__ else "response")
                if attempt or exc.status not in {500, 502, 503, 504}:
                    unavailable.append(path)
                    return None
                sleep(0.15)

    health = get("/health")
    st.title("Trading Overview")
    ai_led = (health or {}).get("paper_decision_mode") == "AI_LED"
    us_ai_watch = us and ((health or {}).get("monitoring_capacity") or {}).get("provider") == "alpaca"
    actual = (is_us_actual_paper(health) or ai_led if us else is_india_actual_paper(health))
    if not (actual or (is_us_experimental(health) if us else is_india_experimental(health))):
        st.warning(f"{market_code} paper worker could not be verified.")
        return
    now = _stamp(health.get("timestamp")) or datetime.now(_zone())
    quote_status = health.get("execution_data_status") or {}
    portfolio = get("/portfolio") or {}
    if portfolio and portfolio.get("base_currency") != ("USD" if us else "INR"):
        st.error("Paper account currency does not match the selected market.")
        return
    position_data = get("/positions")
    positions = position_data.get("positions") if position_data is not None else None
    orders = get("/orders") or []
    strategy_metrics = get("/paper/strategy-performance") or {}
    loop = get("/paper/loop") or {}
    if ai_led and not us and os.environ.get("INDIA_RESEARCH_ASSISTANT") == "true":
        loop.setdefault("research_runs_with_entries_paused", True)
    market = get("/markets/status", selected_market=market_code) or {}
    instruments = {row["instrument_id"]: row for row in get("/instruments", market=market_code) or []}
    progress = loop.get("progressive_research") or {}
    last_run = (loop.get("research") or {}).get("run_id")
    run_ids = list(dict.fromkeys([*progress.get("runs", []), *([last_run] if last_run else [])]))
    ledger_path = (os.environ.get("US_DASHBOARD_LEDGER", str(_US_DATA / "us-synthetic-paper.db"))
                   if us else os.environ.get("INDIA_DASHBOARD_LEDGER"))
    broker, proposals, marks, evaluations, decisions, pending_research = {}, {}, {}, {}, {}, {}
    ledger_ready = False
    previous_batch = None
    previous_learning = None
    fees_today = None
    outcomes = None
    research_runs = {}
    open_instruments = {row["instrument_id"]: row.get("side") == "SHORT" for row in positions or []}
    ledger_detail = "The simulator ledger path is not configured."
    if ledger_path:
        for attempt in range(2):
            if attempt or "/orders" in unavailable:
                refreshed = get("/orders")
                if refreshed is None:
                    ledger_detail = "The paper API order list could not be read."
                    continue
                orders = refreshed
                unavailable[:] = [path for path in unavailable if path != "/orders"]
            holding_ids = {row["client_order_id"] for row in orders
                           if row["instrument_id"] in open_instruments
                           and _is_holding_entry(row, open_instruments[row["instrument_id"]])}
            try:
                (broker, proposals, marks, evaluations, decisions, pending_research,
                 previous_batch, fees_today, outcomes, research_runs, previous_learning) = _read_ledger(
                    ledger_path, orders, holding_ids, run_ids, now.date().isoformat(), actual=actual, ai_led=ai_led)
            except _LedgerSnapshotMismatch:
                ledger_detail = "The paper API and simulator ledger order records did not match after refreshing."
            except sqlite3.OperationalError:
                ledger_detail = "SQLite could not open or read the configured simulator ledger."
            except (OSError, sqlite3.Error, ValueError):
                ledger_detail = "The configured simulator ledger contains unreadable data."
                break
            else:
                ledger_ready = True
                break
    if not ledger_ready:
        outcomes_data = get("/paper/outcomes", limit=1000)
        if outcomes_data is not None:
            outcomes = outcomes_data.get("outcomes", [])
        fills = get("/paper/fills", limit=1000)
        if fills is not None:
            fees_today = sum(row["fee"] for row in fills["fills"]
                             if (stamp := _stamp(row.get("timestamp"))) and stamp.date() == now.date())
    ranked = {}
    latest_shortlist = None
    for run_id in run_ids:
        payload = research_runs.get(run_id)
        if payload is None:
            run = get(f"/research/autonomous/{quote(run_id, safe='')}") or {}
            payload = run.get("payload", {})
        shortlist = payload.get("shortlist") or {}
        if shortlist.get("market") not in {None, market_code}:
            continue
        if run_id == last_run:
            latest_shortlist = shortlist
        for row in shortlist.get("candidates", []):
            identity = row["instrument_id"]
            previous = ranked.get(identity)
            if previous is None or (row.get("research_at") or "") >= (previous[0].get("research_at") or ""):
                ranked[identity] = row, run_id
    if ai_led and not us:
        watch = (loop.get("progressive_research") or {}).get("watch_results", {})
        ranked = {identity: ({**row, "local_watch": watch.get(identity),
                              "plan": (watch.get(identity) or {}).get("plan", row.get("plan"))}, run_id)
                  for identity, (row, run_id) in ranked.items()}
    feed = {}
    if actual and not us:
        feed = get("/market-data/upstox/status") or {}
        st.caption(f"NIFTY 50 · ACTUAL MARKET PAPER · UPSTOX | "
                   f"{'Connected' if feed.get('connected') else 'Feed unavailable'} | "
                   f"{_time(now)} | Refreshes every 10 seconds")
        protection_error = (loop.get("protective_monitor") or {}).get("last_error")
        if protection_error and loop.get("entry_pause_reason"):
            st.warning(protection_error)
        marks = {quote["instrument_id"]: quote for quote in feed.get("quotes", [])
                 if feed.get("connected") and quote.get("age_seconds") is not None
                 and 0 <= quote["age_seconds"] <= 60}
    elif actual:
        provider = (loop.get("monitoring_capacity") or {}).get("provider")
        st.caption(f"US EQUITIES · ACTUAL MARKET PAPER · {str(provider or 'feed unavailable').upper()} | {_time(now)}")
        marks = {}
    else:
        st.caption(f"{'US EQUITIES · USD' if us else 'NIFTY 50'} · SYNTHETIC TEST   |   "
               f"{loop.get('state', 'Status unavailable')}   |   "
               f"{_time(now)}   |   Refreshes every 10 seconds")
    st.markdown(_STYLES, unsafe_allow_html=True)
    if actual and us:
        capacity = loop.get("monitoring_capacity") or {}
        monitor = loop.get("protective_monitor") or {}
        streaming = capacity.get("streaming") or {}
        with st.expander("US AI Watch readiness", expanded=True):
            _metrics([
                ("Data provider", capacity.get("provider") or "Unavailable"),
                ("Quote source", "One-minute bar closes"
                 if capacity.get("data_kind") == "ACTUAL_MARKET_ONE_MINUTE_BAR"
                 else capacity.get("data_kind") or "Unavailable"),
                ("Streaming entitlement", streaming.get("entitlement") or "Unavailable"),
                ("Subscribed symbols", len(streaming.get("subscriptions") or [])),
                ("Reserved protection slots", streaming.get("protective_slots", "Unavailable")),
                ("Protection monitor", monitor.get("state") or "Unavailable"),
                ("Last source update", _time(capacity.get("latest_source_timestamp"))),
            ])
            blockers = list(capacity.get("blockers") or [])
            if capacity.get("data_kind") == "ACTUAL_MARKET_ONE_MINUTE_BAR":
                blockers.append("US AI Watch requires a verified timestamped bid/ask feed.")
            if blockers:
                st.warning(" · ".join(blockers))
            if monitor.get("last_error"):
                st.caption(monitor["last_error"])
    if ai_led:
        st.caption("Direct AI paper experiment · target-based reward-to-risk admission does not apply"
                   if os.environ.get("INDIA_DIRECT_PAPER_DECISIONS") == "true" else "AI-led paper account")
    if unavailable:
        st.warning("Some data sources could not be read: " + ", ".join(dict.fromkeys(unavailable)))
    if not ledger_ready:
        st.warning(ledger_detail + " Order reconciliation, cash reservations, and persisted quote detail may be unavailable.")
    completed = ([row for row in outcomes if _stamp(row.get("closed_at"))
                  and _stamp(row["closed_at"]).date() == now.date()] if outcomes is not None else None)
    today = sum(row["net_pnl"] for row in completed) if completed is not None else None
    orders.sort(key=lambda row: row["timestamp"])
    st.subheader("Portfolio summary")
    _metrics(_account_metrics(portfolio, positions, orders, proposals, today, ledger_ready))
    if any(row["status"] in _OPEN and broker.get(row["client_order_id"], {}).get("status") == "CANCELLED"
           for row in orders):
        st.caption("Cash reservations follow the risk ledger, which still reserves cash for an order "
                   "cancelled by the simulator. Opportunity status follows the simulator.")
    close = market.get("regular_close")
    flatten = loop.get("eod_flatten_minutes")
    exit_at = (datetime.combine(now.date(), time.fromisoformat(close), _zone()) - timedelta(minutes=flatten)
               if close and flatten is not None else None)
    _holdings(positions, orders, proposals, evaluations, instruments, loop.get("protective_monitor") or {},
              exit_at, actual=actual)
    pending = [(row["instrument_id"], row, broker.get(row["client_order_id"], {})) for row in orders
               if _is_entry_to_display(row, broker.get(row["client_order_id"], {}), now.date().isoformat())]
    decision_rows = {instrument: decisions.get((run_id, instrument), {})
                     for instrument, (_, run_id) in ranked.items()}
    upcoming = {instrument: record for instrument, record in ranked.items()
                if instrument not in open_instruments and
                (decision_rows[instrument].get("decision_trace") or {}).get("final_status") != "FILLED"}
    if ai_led and not us and os.environ.get("INDIA_DIRECT_PAPER_DECISIONS") == "true":
        upcoming = {instrument: record for instrument, record in upcoming.items()
                    if record[0].get("decision") in {"BUY", "SHORT"} and record[0].get("plan")
                    and (expiry := _stamp(record[0].get("expires_at"))) is not None and expiry > now}
    if us_ai_watch or (ai_led and not us and os.environ.get("INDIA_CONDITIONAL_WATCH") == "true"):
        st.subheader("US AI Watch candidates" if us_ai_watch else "Conditional watchlist · v2")
        watch_rows = []
        subscribed = set(((loop.get("monitoring_capacity") or {}).get("streaming") or {}).get("subscriptions") or [])
        books = {quote["instrument_id"]: quote for quote in feed.get("quotes", [])}
        closed_ids = {row.get("instrument_id") for row in completed or ()}
        for identity, (row, run_id) in ranked.items():
            if row.get("decision") != "WATCH":
                continue
            trace = (decision_rows[identity].get("decision_trace") or {})
            expiry = _stamp(row["expires_at"])
            status = ("OPEN" if identity in open_instruments else "CLOSED" if identity in closed_ids else
                      "EXPIRED" if expiry is None or expiry <= now else
                      "REJECTED" if trace.get("final_status") in {"REJECTED", "FAILED", "RISK_REJECTED"} else
                      "TRIGGERED" if trace.get("client_order_id") else
                      "ADVISORY" if row.get("condition") == "NONE" else "WATCHING")
            ticker = identity.split(":")[-1]
            book = books.get(identity, {})
            watch_rows.append({"Stock": ticker, "Rank": row.get("rank"),
                               "Direction": row.get("direction"), "Condition": row.get("condition"),
                               "Status": status, "Expiry": _time(expiry),
                               "Reason": trace.get("reason") if us_ai_watch else
                               WATCH_DATA_REASONS.get(trace.get("reason"), trace.get("reason")),
                               **({"IEX subscription": "Streaming" if ticker in subscribed else "Not subscribed"}
                                  if us_ai_watch else {"Bid": book.get("bid"), "Ask": book.get("ask"),
                                  "Quote age (s)": book.get("age_seconds"),
                                  "Quote blocker": book.get("blocker") if book else "UPSTOX_WEBSOCKET_BOOK_MISSING",
                                  "Quote received": _time(book.get("received_at"))}),
                               "Thesis": row.get("reasoning")})
        if watch_rows:
            st.dataframe(watch_rows, hide_index=True)
        else:
            st.caption("No conditional plans in the current research watchlist.")
    phase = quote_status.get("session")
    _opportunities(upcoming, decision_rows, pending, proposals, pending_research, marks, instruments,
                   phase == "REGULAR" if phase else None, ledger_ready, actual=actual)
    _performance(completed, fees_today, now)
    _strategy_performance(strategy_metrics, actual=actual)
    if ai_led and actual and not us and latest_shortlist is not None:
        picks = Counter(row.get("decision") for row in latest_shortlist.get("candidates", []))
        no_trade = int(latest_shortlist.get("status") == "RESEARCH_COMPLETE" and not picks)
        _metrics([("Latest AI BUY", picks["BUY"]), ("Latest AI WATCH", picks["WATCH"]),
                  ("Latest AI NO_TRADE rounds", no_trade)])
        reasons = Counter()
        for row in decisions.values():
            trace = row.get("decision_trace") or {}
            reason = (trace.get("reason") or "").split(":", 1)[0]
            if reason and reason != "NOT_AI_SHORTLISTED":
                reasons[reason] += 1
        if reasons:
            with st.expander("Recorded entry decisions and rejection counts"):
                st.dataframe([{"Reason": WATCH_DATA_REASONS.get(reason, reason), "Evaluations": count}
                              for reason, count in reasons.most_common()], hide_index=True)
    _research_view(ranked, decisions, loop, market, now, previous_batch, latest_shortlist)
    if ai_led and not us:
        archive = Path("outputs/ai-led-paper-research/in-assistant-relative.db").resolve()
        if archive.is_file():
            try:
                with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                    prior = [json.loads(row[0]) for row in db.execute(
                        "SELECT payload FROM audit_log WHERE action='PLAN_RECORDED' AND entity_type='ai_paper_plan' "
                        "ORDER BY seq DESC LIMIT 5")]
            except (sqlite3.Error, ValueError):
                prior = []
            if prior:
                with st.expander("Prior acceptance watchlist"):
                    st.dataframe([{"Symbol": row["symbol"], "Original decision": row["decision"],
                                   "Status": "Expired" if (_stamp(row.get("expires_at")) or now) <= now
                                   else "Acceptance only", "Reason": row.get("level_rationale")} for row in prior],
                                 hide_index=True)
    expected_audit_ledger = (_US_DATA / "us-synthetic-paper.db" if us else
                             Path("outputs/india-multi-strategy-evaluation.db"))
    audit_verified = ledger_ready and Path(ledger_path).resolve() == expected_audit_ledger.resolve()
    if audit_verified:
        _ai_shadow_view(str(_US_DATA) if us else os.environ.get("INDIA_DASHBOARD_AI_SHADOW_DIR"),
                        now.date().isoformat())
    if not actual:
        _market_opportunity_audit(now.date().isoformat(), audit_verified)
    with st.expander("Persistent paper learning"):
        saved_close = None
        historical = None
        if lessons := strategy_metrics.get("india_watch_learning"):
            _metrics([("Learning status", lessons["sample_status"]),
                      ("Closed paper trades analyzed", lessons["trades_analyzed"]),
                      ("Rejected setups with later observations", lessons["rejected_forward_checks"])])
            st.caption("Later recorded closes measure price movement. They do not represent fills.")
            if lessons["strategy_performance"]:
                st.dataframe(lessons["strategy_performance"], hide_index=True)
        if ai_led and ledger_ready:
            folder = Path(ledger_path).parent / "closing-evidence"
            reports = sorted(folder.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
            if reports:
                try:
                    summary = json.loads(reports[0].read_text(encoding="utf-8"))
                    st.caption(f"Private closing evidence · {summary['session']} · {summary['version']}")
                    saved_close = summary.get("session")
                    if counts := summary.get("plan_status_counts"):
                        st.write(counts)
                    elif not us:
                        st.write(f"Closed paper trades · {summary.get('closed_trades', 0)}")
                        local = summary.get("local_learning") or {}
                        if reference := (local.get("comparisons") or {}).get("reference"):
                            st.caption(f"Shadow replay · {reference['attempts']} rejected setups reviewed "
                                       f"· {reference['closed_trades']} simulated trades")
                    st.write("Net P&L", _money(summary.get("net_pnl"), signed=True))
                except (OSError, ValueError, KeyError):
                    st.caption("Closing evidence is unavailable.")
            latest_close = (loop.get("local_learning") or {}).get("latest_close") or {}
            if (not us and latest_close.get("status") == "LOCAL_REPORT_FAILED"
                    and (saved_close or "") < latest_close.get("session", "")):
                st.warning(f"Paper close report failed for {latest_close['session']} "
                           f"({latest_close.get('error_type', 'unknown error')}).")
            if historical := (latest_shortlist or {}).get("historical_learning_receipt"):
                if not us:
                    st.caption(f"Research context · {historical.get('status', 'Unknown')} · "
                               f"{_time(historical.get('sent_at'))}")
                    for finding in (historical.get("india_paper_learning") or {}).get("findings", ()):
                        st.write(finding)
                    st.json(historical, expanded=False)
                else:
                    st.write("Historical context receipt", historical)
        close_review = paper_close_learning(market_code, now) if audit_verified else None
        if close_review:
            st.caption(f"Subscription closing review · {close_review['session']} · {close_review['status']}")
            st.markdown(close_review["analysis"])
            st.write("Guidance available for the next batch", close_review["guidance_version"])
            for message in close_review["guidance"]:
                st.write(message)
            if cohorts := close_review.get("trade_cohorts"):
                st.dataframe([{"Guidance version": label, **metrics} for label, metrics in cohorts.items()],
                             hide_index=True, width="stretch")
        records = [latest_shortlist, *(payload.get("shortlist") for payload in research_runs.values())]
        recent_receipt = max((item for record in records if record
                              and (item := record.get("learning_receipt"))),
                             key=lambda item: _stamp(item["sent_at"]), default=None)
        if recent_receipt:
            st.caption(f"Applied {recent_receipt['version']} · research batch "
                       f"{recent_receipt['research_batch_id']} · {_time(recent_receipt['sent_at'])}")
            for key in recent_receipt["ids"]:
                if key in GUIDANCE:
                    st.write(GUIDANCE[key])
        close_note = (_US_DATA / f"codex-learning-{now.date().isoformat()}.md"
                      if us and audit_verified else None)
        try:
            advisory = close_note.read_text(encoding="utf-8") if close_note else ""
        except (OSError, UnicodeError):
            advisory = ""
        if advisory:
            st.markdown(advisory)
        if summary := (loop.get("shadow_learning") or {}).get("summary") or previous_learning:
            st.caption(f"{summary.get('session', 'Session unavailable')} · "
                       f"{summary.get('learning_status', 'UNKNOWN')}")
            st.write(summary.get("counts", {}))
            if learning := summary.get("learning"):
                st.write(learning)
        elif not any((advisory, close_review, lessons, saved_close, historical, recent_receipt)):
            st.caption("No persisted learning summary is available for this account.")
    st.subheader("Recent completed trades")
    if outcomes:
        rows = sorted(outcomes, key=lambda row: row["closed_at"], reverse=True)[:20]
        st.dataframe([{
            "Stock": _stock(row["instrument_id"], instruments),
            "Strategy": _strategy_label((row.get("attribution") or {}).get("strategy_id")),
            "Buy": _money(row["entry_price"]), "Sell": _money(row["exit_price"]),
            "Quantity": row["exit_quantity"], "Exit reason": ", ".join(row["exit_reasons"]),
            "Charges": _money(row["fees"]), "Net P&L": _money(row["net_pnl"], signed=True),
            "Closed": _time(row["closed_at"]),
        } for row in rows], hide_index=True, width="stretch")
    else:
        st.caption("No completed paper trades." if outcomes is not None else "Completed-trade data unavailable.")


_STYLES = """
<style>
.in-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,155px),1fr)); gap:10px;
           margin:8px 0 14px; }
.in-tile { border:1px solid #8793a53b; background:#8495ad0b; border-radius:12px; padding:12px 14px;
           min-width:0; }
.in-tile span { display:block; font-size:.81rem; opacity:.8; margin-bottom:4px; }
.in-tile strong { display:block; font-size:1.06rem; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }
.in-cardhead { display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;
                margin-bottom:8px; }
.in-badge { border:1px solid #8693a65a; border-radius:999px; padding:3px 10px; font-size:.8rem; }
.in-badge.waiting { background:#f4ac2520; color:#946008; border-color:#f4ac256a; }
.in-tile .gain { color:#16865e; }
.in-tile .loss { color:#bd3b47; }
@media (prefers-color-scheme: dark) {
  .in-tile .gain { color:#56d5a3; } .in-tile .loss { color:#ff8895; }
  .in-badge.waiting { color:#f6bc55; }
}
</style>
"""
