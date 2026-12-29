"""API-backed Streamlit dashboard for research, paper proposals and monitoring."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

import streamlit as st

from . import views
from .client import ApiClient, ApiError
from .india_overview import (
    is_india_actual_paper, is_india_experimental, is_us_actual_paper, is_us_experimental, trading_overview,
)
from ..core.api_contract import dashboard_compatibility_problem

_COLORS = {"paper": "#1f6feb", "live": "#d1242f", "unknown": "#6e7781"}


def _styles() -> None:
    st.markdown("""
        <style>
        .block-container {max-width: 1440px; padding-top: 1.6rem; padding-bottom: 3rem;}
        [data-testid="stMetric"] {background: #f6f8fa; border: 1px solid #e5e9ef;
            padding: 16px 18px; border-radius: 12px;}
        [data-testid="stMetricLabel"] p {color: #596579; font-size: .9rem;}
        h1, h2, h3 {letter-spacing: -.02em;}
        </style>
    """, unsafe_allow_html=True)


def _banner(label: str, level: str) -> None:
    st.markdown(
        f"<div style='background:{_COLORS[level]};color:white;padding:12px;border-radius:6px;"
        f"text-align:center;font-size:1.4rem;font-weight:700'>{label}</div>",
        unsafe_allow_html=True)


def _safe(client: ApiClient, path: str, **params: Any) -> Any:
    try:
        return client.get(path, **params)
    except ApiError as exc:
        st.warning(str(exc))
        return None


def _table(df: Any, empty: str = "No data yet.") -> None:
    if df is None or len(df) == 0:
        st.info(empty)
    else:
        st.dataframe(df, width="stretch")


def main() -> None:
    st.set_page_config(page_title="Trading Monitor", layout="wide")
    _styles()
    clients = ApiClient.worker_clients_from_env()
    worker = "DEFAULT"
    if len(clients) > 1:
        worker = st.sidebar.selectbox(
            "Market workspace",
            list(clients),
            format_func=lambda market: (
                "India" if market == "IN"
                else "United States — paper trading"),
            key="market_api_context",
            help=(
                "Switches the dashboard to a different worker endpoint."),
        )
    elif len(clients) == 1:
        worker = next(iter(clients))
        if worker not in {"DEFAULT", "IN"}:
            st.caption(f"Market context: {worker} paper API")
    client = clients[worker]

    try:
        health = client.get("/health")
    except ApiError as exc:
        health = None
        st.error(str(exc))
    if health is not None and worker != "DEFAULT":
        mismatch = ApiClient.worker_market_problem(worker, health)
        if mismatch is not None:
            st.error(mismatch)
            st.json(health)
            return
    problem = dashboard_compatibility_problem(health)
    if problem is not None:
        st.error(problem)
        st.warning(
            "Interactive dashboard controls are unavailable until matching API/dashboard versions "
            "are running. This does NOT pause an already-running paper loop. Do not start another "
            "worker or bypass entry gates. Review schema compatibility and arrange an authorized "
            "controlled restart; this page does not restart services or migrate databases.")
        if health is not None:
            st.subheader("Read-only API health (compatibility unverified)")
            st.json(health)
        if st.sidebar.button("Refresh"):
            st.rerun()
        return
    personal = bool(health and health.get("application_mode") == "PERSONAL_RESEARCH")
    provider = (health or {}).get("checks", {}).get("market_data_provider", {}).get("detail", "")
    capacity = (health or {}).get("monitoring_capacity") or {}
    paper_label = None
    if health and health.get("trading_mode") == "PAPER" and not personal:
        if health.get("upstox_market_data"):
            paper_label = "ACTUAL MARKET PAPER · UPSTOX"
        elif capacity.get("data_kind") == "ACTUAL_MARKET_ONE_MINUTE_BAR":
            paper_label = "ACTUAL MARKET PAPER · TWELVE DATA"
        elif provider.startswith("mock "):
            paper_label = "SYNTHETIC TEST"
    pages = [
        "Overview", "Daily journal", "Research", "Signals", "Positions & orders", "Performance",
        "Strategies", "News & AI", "Risk & health", "Audit log", "Market Watch",
    ]
    if worker == "IN":
        pages.insert(0, "India manual research")
    overview_market = ("IN" if is_india_actual_paper(health) or is_india_experimental(health) else
                       "US" if is_us_actual_paper(health) or is_us_experimental(health) or (
                           (health or {}).get("paper_decision_mode") == "AI_LED" and worker == "US") else None)
    if overview_market:
        pages.insert(0, "Trading Overview")
    if (is_india_actual_paper(health) and health.get("paper_decision_mode") == "AI_LED"
            and os.environ.get("INDIA_CONDITIONAL_WATCH") == "true"):
        pages.insert(1, "AI Trading Assistant")
        pages.insert(2, "Historical Learning")
    page = st.sidebar.radio("Navigate", pages, key=f"navigate_{worker}")
    if page == "Trading Overview":
        if paper_label:
            _banner(paper_label, "paper")
        trading_overview(client, overview_market)
        return
    if page == "AI Trading Assistant":
        from .india_assistant import trading_assistant

        trading_assistant(client, health)
        return
    if page == "Historical Learning":
        from .india_assistant import historical_learning_view

        historical_learning_view()
        return
    label, level = views.mode_banner(health)
    if personal:
        label = "INDIA RESEARCH · PAPER ORDERS DISABLED"
    if worker == "IN" and health and health.get("trading_mode") == "PAPER":
        provider = health.get("checks", {}).get("market_data_provider", {}).get("detail", "")
        if provider.startswith("mock "):
            india = _safe(client, "/india/live/readiness") or {}
            if india.get("broker_adapter_wired") and not india.get("live_trading_enabled"):
                label = "INDIA LIVE RESEARCH · BROKER READ-ONLY"
                st.caption("The general quote and strategy views use the mock provider.")
            elif not personal:
                label = "INDIA SYNTHETIC PAPER"
                st.caption("The mock provider supplies synthetic prices when seeded.")
    if worker == "US" and health and health.get("trading_mode") == "PAPER":
        provider = health.get("checks", {}).get("market_data_provider", {}).get("detail", "")
        if provider.startswith("mock "):
            label = "US SYNTHETIC PAPER · USD"
    if paper_label and not label.startswith("INDIA LIVE RESEARCH"):
        label = paper_label
    _banner(label, level)
    st.caption(
        "Research uses the platform API. Human decision only; no orders are submitted."
        if personal else
        "Manual research is advisory. Manual proposal acceptance is PAPER-only; "
        "a separately enabled local paper loop can submit risk-checked simulated orders. "
        "Arbitrary orders cannot be entered.")
    if st.sidebar.button("Refresh"):
        st.rerun()
    activity = _paper_activity(client) if health and health.get("trading_mode") == "PAPER" and not personal else None
    if activity is not None:
        loop = activity.get("loop")
        if loop is not None:
            last = loop.get("last") or {}
            # MONITOR/EXITS_ONLY ticks carry no cycle status; show what the loop actually did.
            st.caption(
                f"Local paper loop: {loop['state']} | "
                f"Last tick: {last.get('action', 'none')}"
                f"{' (' + last['status'] + ')' if last.get('status') else ''}"
                f"{' at ' + last['at'] if last.get('at') else ''} | "
                "When enabled, the loop may submit simulated orders through deterministic strategy and risk checks.")
            progress = loop.get("progressive_research")
            if worker in {"IN", "US"} and progress:
                label = "Progressive Nifty 50 research" if worker == "IN" else "Progressive US research"
                with st.expander(label, expanded=True):
                    st.caption(f"Batch {progress['batch']} · {len(progress['assessed'])} assessed · "
                               f"{progress['remaining']} remaining")
                    st.write("Monitored: " + (", ".join(progress["monitored"]) or "None"))
                    st.write("Qualified: " + (", ".join(progress["qualified"]) or "None"))
                    if progress.get("stop_reason"):
                        st.caption(progress["stop_reason"])
                    _table(views.frame([{"symbol": symbol, **decision}
                                       for symbol, decision in progress["decisions"].items()]),
                           "No candidate decisions recorded in this round.")
            shadow = loop.get("shadow_learning")
            if worker in {"IN", "US"} and shadow is not None:
                with st.expander("Synthetic shadow monitoring"):
                    st.caption("Software-testing evidence. Hypothetical outcomes are separate from paper trades.")
                    st.write(f"Observed symbols: {shadow['observed_symbols']}")
                    if shadow.get("error"):
                        st.warning(f"Shadow sampling error: {shadow['error']}")
                    summary = shadow.get("summary")
                    if summary:
                        st.write(summary["counts"])
                        st.caption(summary["limits"])
                        note = summary.get("learning") or {}
                        if note.get("thesis"):
                            st.write(note["thesis"])
                            for point in note.get("supporting_points", []) + note.get("counterpoints", []):
                                st.write(point)
                        else:
                            st.write(f"End-of-day AI review: {summary['learning_status']}")
        diagnostics = _safe(client, "/paper/diagnostics") if loop and loop.get("state") != "DISABLED" else None
        if diagnostics is not None:
            st.caption(views.paper_diagnostics_line(diagnostics))
            if diagnostics.get("selection_mode") == "EXPLORATORY_UNVALIDATED":
                st.warning(diagnostics["detail"])
            elif diagnostics.get("automatic_entries") == "BLOCKED_NO_VALIDATED_STRATEGY":
                st.warning(diagnostics["detail"])

    if page == "India manual research":
        _india_manual_research(client)
    elif page == "Overview":
        _overview(client, health, activity, worker, personal)
    elif page == "Daily journal":
        _daily_journal(client, health, personal)
    elif page == "Research":
        if personal:
            _personal_research(client)
            _personal_results(client)
        else:
            _research(client, activity)
            _opportunities(client, activity)
    elif page == "Signals":
        _signals(client)
    elif page == "Positions & orders":
        _portfolio(client)
        _orders(client)
    elif page == "Performance":
        _pnl(client)
        _strategies(client, activity)
    elif page == "Strategies":
        _strategies(client, activity)
    elif page == "News & AI":
        _news(client, activity)
    elif page == "Risk & health":
        _risk(client)
        _health(health, activity, client=client)
    elif page == "Audit log":
        _audit(client)
    else:
        _market_watch(client, paper_loop=(activity or {}).get("loop"))


def _india_manual_research(client: ApiClient) -> None:
    st.title("India manual research")
    st.caption("Recommendations are advisory. Journal fills are user-entered.")
    with st.form("india_manual_add"):
        symbol = st.text_input("NSE symbol")
        if st.form_submit_button("Add to watchlist"):
            try:
                client.post("/watchlist", {"instrument_id": f"XNSE:{symbol.strip().upper()}"})
            except ApiError as exc:
                st.error(str(exc))
    key_file = os.environ.get("INDIA_PUBLIC_RESEARCH_KEY_FILE")
    universe_file = os.environ.get("INDIA_PUBLIC_RESEARCH_UNIVERSE_FILE")
    if key_file and universe_file and st.button("Research Nifty 50 with OpenAI"):
        script = Path(__file__).resolve().parents[3] / "scripts" / "india_public_research.py"
        try:
            with st.spinner("Searching public sources…"):
                result = subprocess.run([sys.executable, str(script), "--universe", universe_file,
                                         "--api-key-file", key_file], check=True, capture_output=True,
                                        text=True, timeout=100)
            st.session_state["india_manual_shortlist"] = json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            st.error("Public web research timed out. You can still add symbols manually.")
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip()
            safe = detail in {
                "Public research returned an invalid shortlist.",
                "Public research request failed to reach OpenAI.",
                "Expected the reviewed 50-symbol NSE universe.",
            }
            if not safe and detail.startswith("Public research request failed with HTTP "):
                status = detail.removeprefix("Public research request failed with HTTP ").rstrip(".")
                safe = len(status) == 3 and status.isascii() and status.isdigit()
            st.error(detail if safe else "The local public research command failed.")
        except (OSError, ValueError):
            st.error("The local public research command could not be read.")
    upload = st.file_uploader("Import an OpenAI public research shortlist", type=["json"])
    if upload is not None or "india_manual_shortlist" in st.session_state:
        try:
            data = (json.loads(upload.getvalue()) if upload is not None
                    else st.session_state["india_manual_shortlist"])
            candidates = [row for row in data["candidates"] if isinstance(row, dict)][:25]
            st.caption(f"Research timestamp {data.get('research_timestamp', 'unavailable')}")
            if candidates:
                st.dataframe(candidates)
            else:
                st.info("No candidates met the public evidence checks in this run.")
            if candidates and st.button("Add shortlist to watchlist"):
                for candidate in candidates:
                    try:
                        client.post("/watchlist", {"instrument_id": f"XNSE:{candidate.get('symbol', '')}"})
                    except ApiError as exc:
                        st.warning(str(exc))
        except (ValueError, TypeError, KeyError):
            st.error("The file does not contain a readable shortlist.")

    @st.fragment(run_every=30)
    def show_candidates():
        report = _safe(client, "/india/manual/research") or {}
        rows = [row for row in report.get("candidates", [])
                if row["symbol"] not in st.session_state.get("india_manual_rejected", [])]
        _table(views.frame(rows), "Add a symbol to begin monitoring.")
        for row in rows:
            if row["decision"] != "BUY":
                continue
            st.warning(f"{row['symbol']} BUY · {row['quantity']} shares at ₹{row['entry']:.2f}")
            st.button("Accept", key=f"manual_accept_{row['symbol']}", disabled=True,
                      help="The official Publisher workflow awaits validation.")
            if st.button("Reject", key=f"manual_reject_{row['symbol']}"):
                st.session_state.setdefault("india_manual_rejected", []).append(row["symbol"])
                st.rerun(scope="fragment")
    show_candidates()

    with st.expander("Kite Publisher reconciliation"):
        st.caption("Confirming real orders is disabled. This check reads the broker order and trade books.")
        with st.form("india_publisher_readonly"):
            approval_id = st.text_input("Approval ID")
            stop_order_id = st.text_input("Protective stop broker order ID")
            exit_limit = st.number_input("Recorded SELL limit (INR)", min_value=0.0, step=0.05)
            if st.form_submit_button("Verify broker fills and protection"):
                if not approval_id.strip():
                    st.error("Enter the approval ID.")
                else:
                    params = {}
                    if stop_order_id.strip():
                        params["stop_order_id"] = stop_order_id.strip()
                    if exit_limit:
                        params["exit_limit"] = exit_limit
                    result = _safe(client, f"/india/manual/publisher/{quote(approval_id.strip(), safe='')}",
                                   **params)
                    if result is not None:
                        st.json(result)

    st.subheader("Manual fill journal")
    with st.form("india_manual_fill"):
        fill_symbol = st.text_input("Filled symbol")
        side = st.selectbox("Side", ["BUY", "SELL"])
        quantity = st.number_input("Filled quantity", min_value=1, max_value=100, step=1)
        price = st.number_input("Fill price (INR)", min_value=0.01, step=0.05, format="%.2f")
        reference = st.text_input("Unique fill reference")
        if st.form_submit_button("Record fill"):
            try:
                client.post("/india/manual/fills", {
                    "symbol": fill_symbol.strip().upper(), "side": side, "quantity": quantity,
                    "price": price, "operator_reference": reference.strip(),
                })
                st.success("User-entered fill recorded.")
            except ApiError as exc:
                st.error(str(exc))
    result = _safe(client, "/india/manual/fills") or {}
    _table(views.frame(result.get("fills", [])), "No user-entered fills.")


def _day_record_date(row: dict[str, Any], timezone_name: str) -> date | None:
    """Read one persisted event timestamp and convert it to the exchange-local day."""
    value = next((row.get(key) for key in (
        "timestamp", "as_of", "created_at", "requested_at", "evaluated_at",
        "closed_at", "known_at", "updated_at",
    ) if row.get(key)), None)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(ZoneInfo(timezone_name)).date()
    except (ValueError, TypeError):
        return None


def _daily_journal(client: ApiClient, health: Any, personal: bool) -> None:
    st.title("Daily journal")
    market = ((health or {}).get("execution_data_status") or {}).get("market", "US")
    timezone_name = {
        "IN": "Asia/Kolkata", "US": "America/New_York",
    }.get(market, "UTC")
    local_today = datetime.now(ZoneInfo(timezone_name)).date()
    st.caption(
        f"Persisted application activity grouped by the {market} exchange-local date ({timezone_name}). "
        "This view searches recent API history (up to 500 cycles and 1,000 fills/outcomes). "
        "A missing order means no order record was created; read cycle reasons and readiness for why."
    )
    selected_day = st.date_input("Trading day", value=local_today, max_value=local_today)

    orders = _safe(client, "/orders") or []
    fill_response = _safe(client, "/paper/fills", limit=1000) or {}
    fills = fill_response.get("fills", [])
    outcome_response = _safe(client, "/paper/outcomes", limit=1000) or {}
    outcomes = outcome_response.get("outcomes", [])
    portfolio = _safe(client, "/portfolio") or {}
    audit_response = _safe(client, "/audit", limit=2000) or {}
    audit = audit_response.get("entries", [])
    signals = _safe(client, "/signals", limit=1000) or []
    pnl = _safe(client, "/pnl", limit=5000) or []
    risk_response = _safe(client, "/risk", limit=1000) or {}
    decisions = risk_response.get("recent_decisions", [])
    cycles = [] if personal else (_safe(client, "/paper/cycles", limit=500) or [])
    personal_runs = _safe(client, "/research/personal/runs", limit=100) if personal else []
    personal_runs = personal_runs or []

    def by_day(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows
                if _day_record_date(row, timezone_name) == selected_day]
    day_orders = by_day(orders)
    day_fills = by_day(fills)
    day_outcomes = by_day(outcomes)
    day_audit = by_day(audit)
    day_signals = by_day(signals)
    day_pnl = by_day(pnl)
    day_decisions = by_day(decisions)
    day_cycles = by_day(cycles)
    day_personal_runs = by_day(personal_runs)

    metric_cols = st.columns(5)
    metric_cols[0].metric("Research runs", len(day_cycles) + len(day_personal_runs))
    metric_cols[1].metric("Orders created", len(day_orders))
    metric_cols[2].metric("Fills", len(day_fills))
    metric_cols[3].metric("Closed trades", len(day_outcomes))
    net_pnl = sum(float(row.get("net_pnl", 0) or 0) for row in day_outcomes)
    currencies = {row.get("currency") for row in day_outcomes if row.get("currency")}
    pnl_currency = next(iter(currencies)) if len(currencies) == 1 else (
        portfolio.get("base_currency", "") if not currencies else "MULTI")
    metric_cols[4].metric(
        "Closed-trade net P&L", f"{net_pnl:,.2f} {pnl_currency}")

    latest_pnl = max(day_pnl, key=lambda row: str(row.get("timestamp", "")), default=None)
    if latest_pnl:
        st.caption(
            f"Latest saved portfolio snapshot: equity {latest_pnl.get('equity')} · "
            f"daily P&L {latest_pnl.get('daily_pnl')} · "
            f"snapshot time {latest_pnl.get('timestamp')}"
        )
    if not any((day_cycles, day_personal_runs, day_orders, day_fills, day_audit, day_signals)):
        st.info(
            "No persisted trading activity was found for this date. Check Risk & health "
            "for session, feed, quota, or execution blockers.")
    if personal and selected_day == local_today:
        st.caption(
            "India is currently in recommendation-only mode. Research is manual; the API does "
            "not run scheduled scans or place paper orders. A scan saves its findings and any "
            "calendar/data blockers to this journal.")
        if st.button("Run India research now", key="daily_journal_run_india_research"):
            try:
                result = client.post("/research/personal/runs", {
                    "selected_market": market,
                    "top_n": 25,
                    "idempotency_key": uuid4().hex,
                }, timeout=300)
            except ApiError as exc:
                st.error(f"India research could not be saved: {exc}")
            else:
                st.session_state["daily_journal_personal_run"] = result
                st.rerun()
        latest_run = st.session_state.get("daily_journal_personal_run")
        if latest_run and latest_run.get("market_context", {}).get("resolved_market") == market:
            st.caption(
                f"Latest scan: {latest_run.get('status')} · {latest_run.get('run_id')} · "
                f"{len(latest_run.get('recommendations', []))} recommendations. "
                "See Research for diagnostics and persisted evidence.")

    st.subheader("Research and paper cycles")
    _table(views.frame([
        {key: row.get(key) for key in ("run_id", "as_of", "status", "stage", "updated_at")}
        for row in day_cycles
    ]), "India is manual research-only; no automatic paper-cycle worker is configured."
        if personal else "No automatic paper cycles recorded for this date.")
    if day_cycles:
        run_ids = [row["run_id"] for row in day_cycles]
        selected_run = st.selectbox("Inspect cycle", run_ids, key="daily_journal_cycle")
        detail = _safe(client, f"/paper/cycles/{quote(selected_run, safe='')}")
        if detail is not None:
            _cycle_outcomes({"cycle": detail})
    if personal:
        _table(views.frame([
            {"run_id": row.get("run_id"),
             "market": row.get("market") or (row.get("market_context") or {}).get("resolved_market"),
             "as_of": row.get("as_of"), "status": row.get("status"),
             "created_at": row.get("created_at")}
            for row in day_personal_runs
        ]), "No saved personal research runs for this date.")
        for run in day_personal_runs:
            with st.expander(
                f"Inspect India research {run.get('run_id', '')[:12]} · "
                f"{run.get('status', 'UNKNOWN')}"):
                st.write(run.get("completion_reason") or run.get("failure") or
                         f"{run.get('actionable_count', 0)} actionable candidates")
                if run.get("batches"):
                    st.caption("Candidate batches searched")
                    _table(views.frame([{
                        "Batch": item.get("batch"), "Scan": item.get("scan_id"),
                        "Status": item.get("status"),
                        "Candidates": item.get("candidate_count"),
                        "Actionable": item.get("actionable_count"),
                        "AI shortlist": (item.get("ai_shortlist") or {}).get("status"),
                    } for item in run["batches"]]))
                diagnostics = run.get("diagnostics", [])
                _table(views.frame([{
                    "Instrument": item.get("instrument_id"),
                    "Session": item.get("session"),
                    "Calendar verified": item.get("calendar_covered"),
                    "Data": item.get("ohlcv_status"),
                    "Reasons": ", ".join(item.get("reasons", [])),
                } for item in diagnostics]), "No candidate diagnostics were saved.")

    st.subheader("Orders and fills")
    _table(views.frame([
        {key: row.get(key) for key in (
            "timestamp", "client_order_id", "symbol", "instrument_id", "side",
            "trade_intent", "order_type", "quantity", "filled_quantity",
            "average_fill_price", "limit_price", "stop_price", "status", "error",
        )} for row in day_orders
    ]), "No orders were created on this date.")
    _table(views.frame([
        {key: row.get(key) for key in (
            "timestamp", "client_order_id", "instrument_id", "side", "quantity",
            "price", "fee", "slippage", "realized_pnl", "currency",
        )} for row in day_fills
    ]), "No fills were recorded on this date.")

    st.subheader("Decisions and audit trail")
    _table(views.frame([
        {key: row.get(key) for key in (
            "timestamp", "instrument_id", "symbol", "side", "strategy", "status", "reasons",
        )} for row in day_signals
    ]), "No signal evaluations were recorded on this date.")
    _table(views.frame([
        {key: row.get(key) for key in (
            "timestamp", "status", "reason", "instrument_id", "order_id", "signal_id",
        )} for row in day_decisions
    ]), "No risk decisions were recorded on this date.")
    chain_status = "intact" if audit_response.get("chain_intact") else "unavailable or failed verification"
    st.caption(f"Audit chain: {chain_status}")
    _table(views.frame([
        {key: row.get(key) for key in ("timestamp", "operator", "action", "entity_type", "entity_id", "details")}
        for row in day_audit
    ]), "No audit events were recorded on this date.")
    st.subheader("Completed trade outcomes")
    _table(views.frame(day_outcomes), "No position episodes were fully closed on this date.")


def _overview(client: ApiClient, health: Any, activity: dict[str, Any] | None,
              worker: str, personal: bool) -> None:
    st.title("Trading overview")
    st.caption("Account state, system status, and the next issue to resolve.")
    portfolio = _safe(client, "/portfolio")
    positions = _safe(client, "/positions")
    readiness = _safe(client, "/paper/market-readiness") if worker == "IN" else None
    india_live = _safe(client, "/india/live/readiness") if worker == "IN" else None
    india_approvals = _safe(client, "/india/live/approvals") if worker == "IN" else None
    india_execution = _safe(client, "/india/live/execution-history") if worker == "IN" else None
    if portfolio:
        currency = portfolio.get("base_currency", "")
        cards = st.columns(4)
        cards[0].metric("Mode", "RESEARCH ONLY" if personal else "PAPER")
        cards[1].metric("Portfolio equity", f"{portfolio['equity']:,.2f} {currency}")
        cards[2].metric("Open positions", len((positions or {}).get("positions", [])))
        cards[3].metric("Today's P&L", f"{portfolio['daily_pnl']:,.2f} {currency}")

    left, right = st.columns([1.2, 1])
    with left:
        st.subheader("System status")
        if health:
            st.write(f"**Market:** {worker} · **API:** {health.get('status', 'UNKNOWN')}")
            st.write(f"**Last market data:** {health.get('last_market_data_timestamp') or 'Not available'}")
        else:
            st.warning("API health is unavailable. Account figures may be out of date.")
        if personal:
            st.error("India paper orders are disabled here. Research and quotes cannot submit orders.")
        elif activity and activity.get("loop"):
            loop = activity["loop"]
            st.write(f"**Paper loop:** {loop.get('state', 'UNKNOWN')}")
            if loop.get("entry_pause_reason"):
                st.warning(f"Entries paused: {loop['entry_pause_reason']}")
    with right:
        st.subheader("India execution readiness" if worker == "IN" else "What to do next")
        if worker == "IN" and readiness:
            st.write(f"**Status:** {readiness.get('india_status', 'UNKNOWN')}")
            blockers = sorted({
                reason for row in readiness.get("india", [])
                for reason in row.get("blockers", [])
            })
            if blockers:
                st.warning("Paper orders stay blocked until these prerequisites are verified:")
                for blocker in blockers:
                    st.markdown(f"- `{blocker}`")
            elif not personal:
                st.success("Market prerequisites passed. Each order still needs fresh quote and risk checks.")
            if india_live:
                st.divider()
                st.write(f"**India mode:** {india_live.get('mode', 'PAPER')}")
                if india_live.get("live_trading_enabled"):
                    st.error("Live execution is not declared ready. Keep entries paused until all blockers are resolved.")
                else:
                    st.info("LIVE_TRADING_ENABLED is false. This configuration cannot submit a real order.")
                for blocker in india_live.get("blockers", []):
                    st.markdown(f"- {blocker}")
                limits = india_live.get("pilot_limits") or {}
                if limits:
                    st.caption(
                        f"Pilot limits in INR. Capital {limits['capital_allocation_inr']:,.0f}, "
                        f"per entry {limits['max_position_value_inr']:,.0f}, "
                        f"{limits['max_concurrent_positions']} positions, "
                        f"{limits['max_trades_per_day']} entries per day, "
                        f"daily loss {limits['daily_loss_limit_inr']:,.0f}, "
                        f"cumulative loss {limits['cumulative_pilot_loss_limit_inr']:,.0f}.")
        else:
            st.info("Research is advisory. A signal is not an order; paper orders require risk approval.")
    with st.expander("Detailed health and readiness"):
        if health:
            _table(views.health_checks(health))
        if readiness:
            st.json(readiness)
    if worker == "IN":
        st.subheader("India manual entry approvals")
        if not india_approvals or not india_approvals.get("configured"):
            st.info("Manual approvals need an isolated LIVE_MANUAL ledger and an injected execution service. "
                    "Production trading remains blocked by disabled live flags and readiness gates.")
        else:
            pending = [row for row in india_approvals.get("approvals", [])
                       if row.get("status") == "PENDING"]
            _table(views.frame([{
                "approval_id": row.get("approval_id"), "symbol": row.get("symbol"),
                "side": row.get("side"), "quantity": row.get("quantity"),
                "order_type": row.get("order_type"), "entry": row.get("limit_price"),
                "stop_loss": row.get("risk_snapshot", {}).get("stop_loss"),
                "target": row.get("risk_snapshot", {}).get("target"),
                "estimated_charges": row.get("risk_snapshot", {}).get("estimated_charges"),
                "strategy_version": row.get("strategy_version"), "status": row.get("status"),
                "created_at": row.get("created_at"), "expires_at": row.get("expires_at"),
            } for row in pending]), "No India entry is waiting for approval.")
            operator = st.text_input("Approving operator", key="india_live_operator")
            decision_note = st.text_input("Decision note", key="india_live_approval_note")
            for row in pending:
                with st.container(border=True):
                    st.write(f"**{row.get('symbol')}** · {row.get('side')} · "
                             f"{row.get('quantity')} shares · ₹{row.get('limit_price')}")
                    st.caption(f"Candidate {row.get('candidate_id')} · proposal {row.get('proposal_id')}")
                    approve_col, reject_col = st.columns(2)
                    if approve_col.button("Approve entry", key=f"approve_{row['approval_id']}"):
                        if not operator.strip() or not decision_note.strip():
                            st.error("Enter your name and a decision note before approving.")
                        else:
                            try:
                                result = client.post(
                                    f"/india/live/approvals/{quote(row['approval_id'], safe='')}/approve",
                                    {"operator": operator, "note": decision_note})
                                submission = result.get("order_submission")
                                if isinstance(submission, dict) and submission.get("submitted"):
                                    st.warning(
                                        f"Order accepted by {submission.get('execution_environment', 'unknown')} adapter. "
                                        "Acceptance is not a fill; verify broker status and protection.")
                                else:
                                    st.info("Approval recorded. No broker order was submitted.")
                                st.json(result)
                                st.rerun()
                            except ApiError as exc:
                                st.error(str(exc))
                    if reject_col.button("Reject entry", key=f"reject_{row['approval_id']}"):
                        if not operator.strip() or not decision_note.strip():
                            st.error("Enter your name and a decision note before rejecting.")
                        else:
                            try:
                                client.post(
                                    f"/india/live/approvals/{quote(row['approval_id'], safe='')}/reject",
                                    {"operator": operator, "note": decision_note})
                                st.success("Approval rejected.")
                                st.rerun()
                            except ApiError as exc:
                                st.error(str(exc))
            controls = _safe(client, "/india/live/readiness")
            if controls and controls.get("approval_decision_routes_wired"):
                if st.button("Pause India live entries", key="india_live_pause"):
                    try:
                        client.post("/india/live/control/pause", {
                            "operator": operator or "dashboard-user",
                            "note": "dashboard emergency pause"})
                        st.success("India live entries paused.")
                        st.rerun()
                    except ApiError as exc:
                        st.error(str(exc))
                if st.button("Disable India automated trading", key="india_live_disable_auto"):
                    try:
                        client.post("/india/live/control/automation/disable", {
                            "operator": operator or "dashboard-user",
                            "note": "dashboard automation disabled"})
                        st.success("India automation disabled.")
                        st.rerun()
                    except ApiError as exc:
                        st.error(str(exc))
                if st.button("Cancel pending India entry orders", key="india_live_cancel_entries"):
                    try:
                        result = client.post("/india/live/control/cancel-pending-entries", {})
                        st.warning("Cancellation requests sent. Check broker status; a request is not confirmation.")
                        st.json(result)
                        st.rerun()
                    except ApiError as exc:
                        st.error(str(exc))
                emergency_confirmed = st.checkbox(
                    "I understand this requests exits only for reconciled managed positions",
                    key="india_live_emergency_confirm")
                if st.button("Emergency exit managed India positions",
                             key="india_live_emergency_exit", disabled=not emergency_confirmed):
                    if not operator.strip() or not decision_note.strip():
                        st.error("Enter your name and an emergency exit reason.")
                    else:
                        try:
                            result = client.post("/india/live/control/emergency-exit", {
                                "operator": operator, "note": decision_note})
                            st.error("Emergency exit flow completed or escalated; verify every broker order and unresolved position.")
                            st.json(result)
                            st.rerun()
                        except ApiError as exc:
                            st.error(str(exc))

        st.subheader("India live execution history")
        if not india_execution or not india_execution.get("configured"):
            st.info("No isolated India live ledger is configured. Paper history is shown in the paper trading views.")
        else:
            execution_environment = india_execution.get("execution_environment", "UNKNOWN")
            if execution_environment == "MOCK":
                st.warning("MOCK execution history: synthetic records, not Zerodha account activity.")
            elif execution_environment == "SANDBOX":
                st.info("Kite sandbox activity is simulated and is not a production account.")
            elif execution_environment == "PRODUCTION":
                st.error("Kite production account history. Accepted orders are not necessarily filled or protected.")
            summary = india_execution.get("summary", {})
            monitor = india_execution.get("monitor")
            if monitor:
                persisted = monitor.get("persisted_health") or {}
                health = persisted.get("status", "NOT_YET_CHECKED")
                (st.success if health == "HEALTHY" else st.error)(
                    f"India protective monitor: {health} · "
                    f"consecutive failures: {monitor.get('consecutive_failures', 0)}")
                if monitor.get("last_result"):
                    st.json(monitor["last_result"])
            reconciliation = india_execution.get("reconciliation")
            if reconciliation:
                state = reconciliation.get("status", "UNKNOWN")
                (st.success if state == "MATCHED" else st.error)(
                    f"Broker reconciliation: {state} Â· {reconciliation.get('detail', '')}")
            else:
                st.warning("Broker reconciliation has not been recorded.")
            metrics = st.columns(4)
            metrics[0].metric("Live orders", summary.get("orders", 0))
            metrics[1].metric("Broker fills", summary.get("fills", 0))
            metrics[2].metric("Actual charges", f"₹{summary.get('actual_charges', 0):,.2f}")
            metrics[3].metric("Realized net P&L", f"₹{summary.get('realized_net_pnl', 0):,.2f}")
            st.caption(
                f"Estimated charges: ₹{summary.get('estimated_charges', 0):,.2f} · "
                f"fills awaiting charge confirmation: {summary.get('charges_pending_fills', 0)}")
            st.caption(summary.get("pnl_basis", "Persisted execution ledger"))
            pilot = india_execution.get("pilot_limits") or {}
            usage = india_execution.get("pilot_usage") or {}
            st.markdown("**India pilot risk limits**")
            risk_cards = st.columns(4)
            risk_cards[0].metric("Allocated capital", f"₹{pilot.get('capital_allocation_inr', 0):,.0f}")
            risk_cards[1].metric("Per-position cap", f"₹{pilot.get('max_position_value_inr', 0):,.0f}")
            risk_cards[2].metric("Simultaneous exposure", f"₹{pilot.get('max_simultaneous_exposure_inr', 0):,.0f}")
            risk_cards[3].metric("Capital reserve", f"₹{pilot.get('minimum_capital_reserve_inr', 0):,.0f}")
            risk_cards = st.columns(4)
            risk_cards[0].metric("Concurrent positions", pilot.get("max_concurrent_positions", 0))
            risk_cards[1].metric("Entries today", f"{usage.get('trades_today', 0)} / {pilot.get('max_trades_per_day', 0)}")
            risk_cards[2].metric("Daily loss gate", f"₹{pilot.get('daily_loss_limit_inr', 0):,.0f}")
            risk_cards[3].metric("Cumulative pilot loss", f"₹{pilot.get('cumulative_pilot_loss_limit_inr', 0):,.0f}")
            st.caption(
                f"Ledger losses today: ₹{usage.get('daily_realized_loss_inr', 0):,.2f} · "
                f"recorded charges: ₹{usage.get('daily_charges_inr', 0):,.2f} · "
                f"unconfirmed fills: {usage.get('charges_pending_fills', 0)}. "
                "A fresh quote mark-to-market check is added before every entry; monitoring and exits continue at the loss gate.")
            st.markdown("**Orders**")
            _table(views.frame(india_execution.get("orders", [])), "No India live orders recorded.")
            st.markdown("**Fills**")
            _table(views.frame(india_execution.get("fills", [])), "No India live fills recorded.")
            st.markdown("**Position episodes**")
            _table(views.frame(india_execution.get("episodes", [])),
                   "No India live position episodes recorded.")
            st.markdown("**Protective and exit orders**")
            _table(views.frame(india_execution.get("exit_orders", [])),
                   "No India protective or exit orders recorded.")
            st.markdown("**Exit coordination**")
            _table(views.frame(india_execution.get("exit_coordination", [])),
                   "No coordinated exit is active or recorded.")
            st.markdown("**Monitoring alerts and decisions**")
            _table(views.frame(india_execution.get("monitor_events", [])),
                   "No India monitor alerts recorded.")
            if execution_environment in {"MOCK", "SANDBOX", "PRODUCTION"} and st.button(
                    "Refresh protective exit status", key="india_live_refresh_exits"):
                try:
                    st.json(client.post("/india/live/exits/refresh", {}))
                    st.rerun()
                except ApiError as exc:
                    st.error(str(exc))


def _market_watch(client: ApiClient, *, paper_loop: dict | None = None) -> None:
    st.header("Market Watch")
    st.caption(
        "Shared canonical registry and watchlist. Quotes are observations, not orders or risk approvals. "
        "Refresh is explicit; missing prices are never zero. No live execution.")
    profiles = _safe(client, "/market-watch/markets")
    if not profiles:
        st.warning("No enabled markets are available.")
        return
    market = st.selectbox("Watch market", [row["market"] for row in profiles],
                          key="watch_market")
    profile = next(row for row in profiles if row["market"] == market)
    readiness = _safe(client, "/paper/market-readiness")
    if readiness is not None:
        st.caption(f"Execution worker: {readiness['execution_market']} | PAPER | SINGLE_MARKET. "
                   "Watch selection does not switch execution.")
        if market == "IN":
            with st.expander("Instrument-level paper readiness"):
                st.json(readiness["india"])
    if market == "IN":
        diagnostics = _safe(client, "/paper/diagnostics") if paper_loop else None
        if (diagnostics and diagnostics.get("selection_mode") == "EXPLORATORY_UNVALIDATED"
                and paper_loop.get("market") == "IN"):
            if paper_loop.get("entries_enabled") is True:
                paper = "ENABLED — subject to strategy and risk checks"
            else:
                reason = paper_loop.get("entry_pause_reason") or paper_loop.get("state", "Unknown reason")
                paper = f"BLOCKED — {reason}"
        else:
            paper = "UNAVAILABLE" if diagnostics is None else "NOT ACTIVE"
        live = _safe(client, "/india/live/readiness") or {}
        if live.get("mode") == "PAPER":
            # The dedicated local India production API owns the live controls.
            try:
                production_client = ApiClient.from_env({
                    **os.environ, "API_BASE_URL": "http://127.0.0.1:8001",
                })
                live = production_client.get("/india/live/readiness")
            except ApiError:
                live = {}
        if live.get("live_trading_enabled") is False:
            production = "BLOCKED — live trading disabled"
        elif live.get("entries_paused") is True:
            production = "BLOCKED — entries paused"
        elif live.get("ready") is False:
            production = "BLOCKED — readiness checks pending"
        elif live.get("ready") is True and live.get("live_trading_enabled") is True:
            production = "READY — approval required"
        else:
            production = "UNAVAILABLE"
        ai = _safe(client, "/intelligence/prospective/readiness") or {}
        st.write(f"**Experimental paper execution:** {paper}")
        st.write(f"**Production execution:** {production}")
        st.write(f"**Market data:** {profile.get('data_origin', 'UNAVAILABLE')}")
        st.write(f"**AI learning:** {str(ai.get('mode', 'UNAVAILABLE')).replace('_', ' ')}")
    st.caption(
        f"{market} | {profile['currency']} | {profile['timezone']} | "
        f"Session: {profile['phase']} | Provider: {profile['provider']} | "
        f"Freshness limit: {profile['max_quote_age_seconds']} seconds")
    if not profile["calendar_covered"]:
        st.warning("Calendar coverage is unavailable. Trading sessions fail closed.")
    if profile["data_origin"] == "SYNTHETIC":
        st.warning("Synthetic mock provider: these prices are not real market observations.")
    else:
        st.caption("Provider provenance is displayed; real-origin and vendor vintages are not independently attested.")
    query = st.text_input("Search symbol, exchange identity or name", key="watch_query")
    result = _safe(client, "/market-watch/instruments", market=market, q=query, limit=50)
    if result and result["items"]:
        choices = {row["instrument_id"]: row for row in result["items"]}
        identity = st.selectbox("Canonical instrument", list(choices), key=f"watch_add_{market}")
        st.json(choices[identity])
        if result["next_cursor"]:
            st.caption("Showing the first 50 matches. Narrow the search to find another instrument.")
        if st.button("Add to shared watchlist", key="watch_add"):
            try:
                client.post("/watchlist", {"instrument_id": identity})
                st.success("Instrument added. No order submitted.")
            except ApiError as exc:
                st.error(str(exc))
    elif result is not None:
        st.info("No matching registered instruments. Import verified master metadata; quotes do not create instruments.")
    rows = _safe(client, "/watchlist", market=market)
    if rows:
        _table(rows)
        identity = st.selectbox("Watched instrument to remove",
                                [row["instrument_id"] for row in rows], key=f"watch_remove_{market}")
        if st.button("Remove from shared watchlist", key="watch_remove"):
            try:
                client.post("/watchlist/remove", {"instrument_id": identity})
                st.rerun()
            except ApiError as exc:
                st.error(str(exc))
        if st.button("Refresh market quotes", key="watch_refresh"):
            try:
                refresh = client.post(
                    f"/market-watch/refresh?market={quote(market, safe='')}", {}, timeout=30)
                _table(refresh["items"])
                if refresh["incomplete"]:
                    st.warning("Refresh was incomplete; unchecked observations retain their original timestamps.")
            except ApiError as exc:
                st.error(str(exc))
    elif rows is not None:
        st.info("No instruments watched in this market.")


def _paper_activity(client: ApiClient) -> dict[str, Any]:
    loop = _safe(client, "/paper/loop")
    activity: dict[str, Any] = {"loop": loop, "cycles": [], "cycle": None, "research": None}
    if loop is None or loop.get("state") == "DISABLED":
        return activity
    cycles = _safe(client, "/paper/cycles", limit=10)
    if cycles is None:
        return activity
    activity["cycles"] = cycles
    if not cycles:
        return activity
    selected = st.sidebar.selectbox(
        "Paper cycle to inspect", [row["run_id"] for row in cycles],
        index=next((index for index, row in enumerate(cycles) if row["status"] == "COMPLETE"), 0),
        format_func=lambda key: next(
            f"{row['as_of']} | {row['status']}" for row in cycles if row["run_id"] == key),
    )
    cycle = _safe(client, f"/paper/cycles/{quote(selected, safe='')}")
    activity["cycle"] = cycle
    if cycle is not None:
        research_id = cycle["payload"].get("research_run_id")
        if research_id:
            activity["research"] = _safe(
                client, f"/research/autonomous/{quote(research_id, safe='')}")
    return activity


def _cycle_outcomes(activity: dict[str, Any]) -> None:
    st.subheader("Persisted paper-cycle outcomes")
    st.caption(
        "COMPLETE means cycle processing finished, not that a trade was placed. "
        "NO_TRADE and NON_ACTIONABLE are expected when strategy conditions are not met.")
    cycle = activity.get("cycle")
    if cycle is None:
        st.info("No paper cycle selected or available.")
        return
    st.caption(f"Cycle: {cycle['run_id']} | Status: {cycle['status']} | As-of: {cycle['as_of']}")
    if cycle["payload"].get("failure"):
        st.error(cycle["payload"]["failure"])
    for candidate in cycle.get("candidates", []):
        trace = candidate["payload"].get("decision_trace") or {}
        if candidate["status"] == "FAILED" and (
            candidate["candidate_id"].startswith("XNSE:") or trace.get("final_status") == "ERROR"
        ):
            reason = trace.get("reason") or "See the candidate decision trace."
            st.error(f"Candidate processing error for {candidate['candidate_id']}. {reason}")
    _table(
        views.cycle_candidates(cycle.get("candidates", [])),
        "Cycle is still processing. Refresh for updates or select a completed cycle."
        if cycle["status"] in {"RUNNING", "RECOVERING"}
        else "No candidates recorded for this cycle.")
    with st.expander("Cycle events and position-management results"):
        st.json({"payload": cycle["payload"], "events": cycle.get("events", [])})
    with st.expander("Candidate decision traces (not order records)"):
        st.json([{"candidate_id": item["candidate_id"],
                  "decision_trace": item["payload"].get("decision_trace"),
                  "trace_status": "RECORDED" if item["payload"].get("decision_trace")
                  else "LEGACY_TRACE_UNAVAILABLE"}
                 for item in cycle.get("candidates", [])])


def _personal_research(client: ApiClient) -> None:
    st.subheader("Personal market research")
    st.warning(
        "RECOMMENDATION ONLY. EXECUTION: NOT SUBMITTED. RISK: NOT FINAL EXECUTION AUTHORITY. "
        "AI confidence is not a probability of profit. Missing AI withholds final BUY/SHORT recommendations.")
    status = _safe(client, "/research/personal/status")
    if status is None:
        return
    initial = _safe(client, "/markets/status")
    if initial is None:
        return
    labels = {"AUTO": "Auto", **{profile["market"]: profile["label"] for profile in initial["profiles"]}}
    selection = st.selectbox(
        "Market", list(labels), format_func=labels.get, key="personal_market_selection")
    context = initial if selection == "AUTO" else _safe(
        client, "/markets/status", selected_market=selection)
    if context is None:
        return
    resolved = context["resolved_market"]
    st.subheader(f"Resolved market: {context['label']}")
    st.caption(
        f"Exchange: {context['exchange']} | Currency: {context['currency']} | "
        f"Timezone: {context['timezone']} | Session: {context['session']} | Status: {context['status']}")
    st.caption(
        f"Exchange-local time: {context['local_timestamp']} | "
        f"Provider: {context['data_provider']} | Resolution: {context['resolution_reason']}")
    if context["ai_status"] == "CONFIGURED":
        st.success("AI: Configured (advisory assessment only)")
    else:
        st.warning("AI: Not configured - deterministic research still available; final BUY/SHORT withheld.")
    for limitation in context["limitations"]:
        st.warning(limitation)
    with st.expander("Market profiles, sessions and universe discovery"):
        st.json({"selected_market": selection, "context": context, "discovery": status["discovery"]})
    options = {item["universe_id"]: item for item in context["universes"]}
    if not options:
        st.error("No single-market research universe is configured for this market.")
        return
    universe_keys = list(options)
    selected_universe = st.selectbox(
        "Research universe", universe_keys,
        index=universe_keys.index(context["default_universe_id"]),
        format_func=lambda key: options[key]["name"], key=f"personal_universe_{resolved}")
    st.caption(
        f"Registered: {options[selected_universe]['instrument_count']} | "
        f"Active/tradable metadata: {options[selected_universe]['eligible_metadata_count']}. "
        "Registration is not proof of data availability or a trade setup.")
    instruments = _safe(client, "/instruments", market=resolved)
    if instruments is None:
        return
    if instruments:
        selected_instrument = st.selectbox(
            "Instrument diagnostics", [item["instrument_id"] for item in instruments],
            key=f"personal_diagnostics_{resolved}")
        if st.button("Check market data and session"):
            diagnostics = _safe(client, f"/research/personal/diagnostics/{quote(selected_instrument, safe='')}")
            if diagnostics is not None:
                st.json(diagnostics)
    strategies = context["supported_strategies"]
    if not strategies:
        st.error("No deterministic strategy is registered.")
        return
    with st.form(f"personal_research_{resolved}"):
        strategy = st.selectbox("Registered deterministic strategy", strategies)
        top_n = st.number_input("Candidates per AI batch", min_value=1, max_value=25, value=25, step=1)
        st.caption(
            "AI ranks evidence-backed stocks first; the deterministic strategy runs on that shortlist. "
            "If no setup matches, the app tries one unseen batch (two batches maximum). "
            "Future or incomplete bars are excluded.")
        submitted = st.form_submit_button("Scan & Research")
    if submitted:
        try:
            result = client.post("/research/personal/runs", {
                "universe_id": selected_universe, "strategy_name": strategy,
                "top_n": int(top_n), "idempotency_key": uuid4().hex,
                "selected_market": selection,
            }, timeout=300)
        except ApiError as exc:
            st.error(str(exc))
        else:
            st.session_state["personal_research_result"] = result
    result = st.session_state.get("personal_research_result")
    if result and result.get("market_context", {}).get("resolved_market") == resolved:
        _recommendations(result)


def _recommendations(result: dict[str, Any]) -> None:
    if result.get("market_context"):
        context = result["market_context"]
        st.caption(
            f"Run market: {context['label']} | Selected: {context['selected_market']} | "
            f"{context['session']} | {context['currency']} | {context['timezone']}")
    st.caption(
        f"Run: {result['run_id']} | Status: {result['status']} | "
        f"As-of: {result['as_of']} | EXECUTION: {result['execution']}")
    if result.get("failure"):
        st.error(result["failure"])
    rows = result.get("recommendations", [])
    recommendation_rows = []
    for row in rows:
        preview = row.get("manual_execution_preview") or {}
        recommendation_rows.append({
            "Rank": row["rank"], "Instrument": row["instrument_id"],
            "Direction": preview.get("direction", row["direction"]),
            "Strategy": preview.get("strategy_decision", "-"),
            "Entry trigger": preview.get("entry_trigger_price"),
            "Stop": preview.get("stop_loss"), "Target": preview.get("profit_target"),
            "Qty suggestion": preview.get("suggested_quantity"),
            "Est. round-trip fees INR": preview.get("estimated_round_trip_charges_inr"),
            "Net R:R estimate": preview.get("risk_reward_after_estimated_charges"),
            "Expires": preview.get("signal_expires_at"),
            "Data source": preview.get("data_source", row.get("data_quality")),
            "Quote time": preview.get("quote_timestamp") or "No live quote",
            "Status": preview.get("status", "RESEARCH_ONLY"),
            "Score": row["score"], "AI": row["ai_status"],
            "Risk flags": ", ".join(row["risk_flags"]), "Reason": row["reason"],
        })
    _table(views.frame(recommendation_rows),
           "No eligible recommendations. See scanner diagnostics below.")
    if result.get("market_context", {}).get("resolved_market") == "IN":
        st.info(
            "Research preview only: no order has been sent. The price timestamp is the "
            "latest completed data bar, not a live Zerodha quote. Verify current Kite price, "
            "session and costs before any manual action; shorts are disabled for the India pilot."
        )
    for row in rows:
        with st.expander(f"{row['instrument_id']} - signal, prices, AI, regime and evidence"):
            st.json(row)
    with st.expander("Scanner diagnostics", expanded=not rows):
        _table(views.frame([{
            "Instrument": item["instrument_id"],
            "Data": item.get("ohlcv_status", item.get("quality_status")),
            "Provider": item.get("provider_status", item.get("payload", {}).get("provider_status")),
            "Calendar covered": item.get("calendar_covered", False),
            "Reasons": ", ".join(item.get("reasons", item.get("payload", {}).get("rejection_reasons", []))),
        } for item in result.get("diagnostics", [])]))
    with st.expander("Full persisted provenance"):
        st.json(result)


def _personal_results(client: ApiClient) -> None:
    st.subheader("Persisted personal recommendations")
    runs = _safe(client, "/research/personal/runs", limit=10)
    if not runs:
        st.info("Run personal research to persist recommendations and rejected-case diagnostics.")
        return
    selected = st.selectbox("Research run", [run["run_id"] for run in runs])
    _recommendations(next(run for run in runs if run["run_id"] == selected))


def _research(client: ApiClient, activity: dict[str, Any] | None = None) -> None:
    if activity is not None:
        st.subheader("Automatic paper research history")
        _table(views.frame([
            {key: row.get(key) for key in ("run_id", "as_of", "status", "stage", "updated_at")}
            for row in activity["cycles"]
        ]), "No automatic paper cycles recorded yet.")
        research = activity.get("research")
        if research is not None:
            with st.expander("Selected cycle's persisted research and strategy context"):
                st.json(research)
    st.subheader("Run market research")
    st.warning(
        "This research form is advisory and never submits orders. AI rankings are advisory, "
        "and model-reported confidence is not calibrated.")
    instruments = _safe(client, "/instruments")
    if instruments is None:
        return
    if not instruments:
        st.info("No instruments are available from the API.")
        return
    options = {
        f"{item['symbol']} ({item['market']} · {item['instrument_id']})":
        item["instrument_id"]
        for item in instruments
    }
    labels = list(options)
    with st.form("market_research"):
        selected = st.selectbox("Instrument", labels)
        st.caption(
            "Optional operator-supplied scores must be based on evidence you have verified. "
            "They are not fetched from a sector/fundamental vendor.")
        components = st.multiselect(
            "Include research components",
            ("volume", "momentum", "sector", "news", "fundamental"),
            default=[],
        )
        scores = {
            component: st.slider(
                f"{component.title()} score (-1 bearish to +1 bullish)",
                min_value=-1.0,
                max_value=1.0,
                value=0.0,
                step=0.05,
                key=f"research_score_{component}",
            )
            for component in components
        }
        submitted = st.form_submit_button("Run research")
    if not submitted:
        return
    observed_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "instrument_id": options[selected],
        "as_of": observed_at,
        "evidence": [
            {
                "component": component,
                "score": score,
                "observed_at": observed_at,
                "source": "dashboard_operator_input",
            }
            for component, score in scores.items()
        ],
    }
    try:
        result = client.post("/research", payload, timeout=300)
    except ApiError as exc:
        st.error(str(exc))
        return
    st.caption(f"Status: {result['status']} · Mode: {result['trading_mode']}")
    if result.get("reason"):
        st.warning(result["reason"])
    for warning in result.get("research_warnings", ()):
        st.warning(warning)
    decision = result.get("decision")
    if decision is not None:
        st.metric(
            "Deterministic aggregate",
            decision["action"],
            f"Confidence: {decision['confidence']:.1f}% (deterministic score, not a forecast)",
        )
        st.write("Reason codes:", ", ".join(decision["reason_codes"]) or "None")
    selection = result.get("selection")
    if selection is not None:
        st.subheader("AI strategy ranking (advisory)")
        st.write(selection["summary"])
        st.dataframe(views.frame(selection["ranked_strategies"]), width="stretch")
        if selection.get("risks"):
            st.write("AI-listed risks:", "; ".join(selection["risks"]))
    signal = result.get("signal")
    if signal is not None:
        st.subheader("Deterministic strategy output")
        st.json(signal)
    if decision is not None:
        with st.expander("Regime and research evidence"):
            st.json({
                "regime": result.get("regime"),
                "research_evidence": result.get("research_evidence"),
                "decision_explanation": decision.get("explanation"),
            })


def _opportunities(client: ApiClient, activity: dict[str, Any] | None = None) -> None:
    if activity is not None:
        _cycle_outcomes(activity)
        if activity.get("research") is not None:
            st.subheader("Advisory candidates from the selected cycle")
            _table(views.research_candidates(activity["research"].get("candidates", [])))
    st.subheader("Rank market opportunities")
    st.warning(
        "AI and research evidence are advisory. Proposals are not risk-approved. "
        "Acceptance is explicit and PAPER-only; sizing and risk checks remain deterministic.")
    instruments = _safe(client, "/instruments")
    if instruments is None:
        return
    if not instruments:
        st.info("No instruments are available from the API.")
        return

    options = {
        f"{item['symbol']} ({item['market']} · {item['instrument_id']})":
        item["instrument_id"]
        for item in instruments
    }
    labels = list(options)
    with st.form("market_opportunities"):
        selected = st.multiselect("Candidate instruments (up to 10)", labels)
        submitted = st.form_submit_button("Rank opportunities")
    if submitted:
        st.session_state.pop("market_intelligence_result", None)
        if not selected:
            st.error("Select at least one instrument.")
        elif len(selected) > 10:
            st.error("Select no more than 10 instruments.")
        else:
            as_of = datetime.now(timezone.utc).isoformat()
            try:
                result = client.post("/intelligence/opportunities", {
                    "instrument_ids": [options[label] for label in selected],
                    "as_of": as_of,
                }, timeout=300)
            except ApiError as exc:
                st.error(str(exc))
            else:
                st.session_state["market_intelligence_result"] = result

    result = st.session_state.get("market_intelligence_result")
    if not result:
        return
    st.caption(
        f"Mode: {result.get('trading_mode', 'UNKNOWN')} · "
        f"as_of: {result.get('as_of', 'unknown')} · "
        f"execution: {result.get('execution', 'UNKNOWN')}")
    proposals = result.get("proposals") or []
    if not proposals:
        st.info("No actionable proposals were produced for this run.")
    else:
        st.dataframe(views.frame([
            {
                "rank": item["rank"],
                "symbol": item["symbol"],
                "market": item["market"],
                "side": item["side"],
                "intent": item.get("intent", "UNSPECIFIED"),
                "order_type": item.get("order_type", "MARKET (legacy)"),
                "strategy": item["strategy"],
                "opportunity_score": item["opportunity_score"],
                "aggregate_score": item["aggregate_score"],
                "entry trigger": item.get("entry_trigger_price", item["entry_price"]),
                "stop": item["stop_loss"],
                "target": item["take_profit"],
                "as_of": item["as_of"],
            }
            for item in proposals
        ]), width="stretch")
        for item in proposals:
            with st.expander(
                f"Rank {item['rank']}: {item['symbol']} {item['side']} "
                f"via {item['strategy']}"):
                st.json({
                    "proposal_id": item["proposal_id"],
                    "regime": item["regime"],
                    "strategy_selection": item["strategy_selection"],
                    "research_evidence": item["research_evidence"],
                    "research_warnings": item["research_warnings"],
                    "explanation": item["explanation"],
                    "risk_status": item["risk_status"],
                })
                with st.form(f"submit_proposal_{item['proposal_id']}"):
                    operator = st.text_input(
                        "Operator", key=f"proposal_operator_{item['proposal_id']}")
                    quantity = st.number_input(
                        "Paper order quantity",
                        min_value=1,
                        max_value=1_000_000_000,
                        value=1,
                        step=1,
                        key=f"proposal_quantity_{item['proposal_id']}",
                    )
                    accept = st.form_submit_button("Submit proposal to PAPER risk gate")
                if accept:
                    if not operator.strip():
                        st.error("Enter the operator name for the audit record.")
                        continue
                    try:
                        health = client.get("/health")
                        if health.get("trading_mode") != "PAPER":
                            st.error("Proposal submission is disabled unless the API confirms PAPER mode.")
                            continue
                        submission = client.post(
                            "/intelligence/proposals/"
                            f"{quote(item['proposal_id'], safe='')}/submit",
                            {"operator": operator.strip(), "quantity": int(quantity)},
                        )
                    except ApiError as exc:
                        st.error(str(exc))
                        continue
                    risk = submission.get("risk_decision") or {}
                    order = submission.get("order") or {}
                    if submission.get("duplicate"):
                        st.info(
                            f"Duplicate acceptance; no new order was sent. "
                            f"Existing paper order status: {order.get('status', 'UNKNOWN')}.")
                    elif risk.get("status") == "APPROVED":
                        st.success(
                            f"Risk approved; paper order status: "
                            f"{order.get('status', 'UNKNOWN')}.")
                    else:
                        st.warning(
                            f"Risk decision: {risk.get('status', 'UNKNOWN')} — "
                            f"{risk.get('reason', 'No reason returned')}")
                    st.json(submission)

    assessments = result.get("assessments") or []
    if assessments:
        with st.expander("Candidate assessments"):
            st.dataframe(views.frame(assessments), width="stretch")


def _markets(client: ApiClient) -> None:
    st.subheader("Global market status")
    data = _safe(client, "/markets")
    _table(views.frame(data["markets"]) if data else None)
    st.subheader("Market regime")
    signals = _safe(client, "/signals", limit=500)
    st.caption(
        "Derived from the regime recorded on recent signals; a dedicated regime engine is not wired in yet.")
    _table(views.regime_counts(signals or []))


def _signals(client: ApiClient) -> None:
    st.subheader("Deterministic signal evaluations (not orders)")
    st.caption("HOLD / NO_TRADE records are abstentions, not actionable BUY/SHORT signals. "
               "A signal is not risk approval or an order; consult actual paper orders and fills.")
    session = _safe(client, "/research/session")
    if session is not None:
        st.subheader("Current market-session AI shortlist")
        st.caption("At most 25 eligible instruments, not 25 required trades. Research can continue "
                   "while entries are paused, within the data budget. Research-only signals cannot be submitted.")
        st.write(f"Research status: {session.get('status', 'UNKNOWN')}")
        if session.get("entry_blocker"):
            st.warning(f"Paper entries blocked: {session['entry_blocker']}")
        payload = ((session.get("run") or {}).get("payload") or {})
        shortlist = payload.get("shortlist") or {}
        evaluation = payload.get("session_evaluation") or {}
        if shortlist.get("reason"):
            st.info(shortlist["reason"])
        _table(views.frame(shortlist.get("candidates") or []), "No current-session AI-ranked candidates.")
        _table(views.frame([
            {key: value for key, value in row.items() if key != "strategy_signal"}
            for row in evaluation.get("candidates", [])
        ]), "No current-session deterministic evaluations.")
        with st.expander("Session research evidence, readiness and actual paper-cycle results"):
            st.json(session)
    risk = _safe(client, "/risk", limit=1000) or {}
    _table(views.top_signals(_safe(client, "/signals", limit=500) or [],
                             decisions=risk.get("recent_decisions")))


def _portfolio(client: ApiClient) -> None:
    st.subheader("Portfolio")
    p = _safe(client, "/portfolio")
    if p:
        c = st.columns(4)
        c[0].metric(f"Equity ({p['base_currency']})", f"{p['equity']:,.2f}")
        c[1].metric("Daily PnL", f"{p['daily_pnl']:,.2f}")
        c[2].metric("Drawdown", f"{p['drawdown']:.2%}")
        c[3].metric("Gross exposure", f"{p['gross_exposure']:,.2f}")
        st.json({k: p[k] for k in ("cash", "sector_exposure",
                "currency_exposure", "fees", "slippage")})
    st.subheader("Open positions")
    pos = _safe(client, "/positions")
    _table(views.frame(pos["positions"])
           if pos else None, "No open positions.")


def _orders(client: ApiClient) -> None:
    st.subheader("Orders")
    st.caption(
        "New paper entries use STOP orders at the strategy trigger price: buys trigger at or above it and short sells at or below it. "
        "A triggered stop fills against the observed quote and can slip past the trigger. "
        "End-of-day monitoring cancels unfilled entries. Manual entries require explicit proposal acceptance; "
        "the enabled local paper loop may submit automatically. Both paths require final RiskEngine approval.")
    only_open = st.checkbox("Open orders only")
    _table(views.frame(_safe(client, "/orders", open_only=only_open)))
    st.subheader("Actual simulated paper fills")
    st.caption("An accepted order is not a fill. Fees, slippage and realized PnL below come from execution.")
    fills = _safe(client, "/paper/fills", limit=100)
    if fills is not None:
        _table(views.frame(fills["fills"]), "No simulated fills recorded.")
    else:
        st.error("Paper fill history unavailable. This is not evidence of an empty fill ledger. "
                 "If the API returned 404, verify the API version/base URL and refresh after "
                 "an operator-controlled API restart.")


def _pnl(client: ApiClient) -> None:
    st.subheader("PnL and drawdown")
    curves = views.pnl_curves(_safe(client, "/pnl") or [])
    if curves.empty:
        st.info("No PnL snapshots recorded yet.")
        return
    st.line_chart(curves[["equity"]])
    st.line_chart(curves[["drawdown"]])
    _table(curves.tail(50))


def _strategies(client: ApiClient, activity: dict[str, Any] | None = None) -> None:
    if activity is not None and activity.get("research") is not None:
        st.subheader("Strategies configured for the selected research run")
        request = activity["research"]["payload"].get("request", {})
        _table(views.frame(request.get("strategy_catalog", [])))
        st.caption("Registration and AI selection do not establish profitability or authorize an order.")
        _table(views.research_candidates(activity["research"].get("candidates", [])))
    st.subheader("Completed paper trades and strategy feedback")
    st.caption("Gross price PnL minus fees = net PnL. Fill prices already include slippage. "
               "Samples are grouped by version, parameters, timeframe, regime and currency; "
               "paper performance is not out-of-sample validation or risk approval.")
    outcomes = _safe(client, "/paper/outcomes", limit=100)
    _table(views.frame(outcomes["outcomes"]) if outcomes else None,
           "No fully closed paper position episodes recorded.")
    feedback = _safe(client, "/paper/strategy-performance")
    if feedback and feedback.get("active_strategies"):
        st.write("Active paper strategies: " + ", ".join(feedback["active_strategies"]))
    _table(views.frame(feedback["performance"]) if feedback else None,
           "No closed paper sample available.")
    st.subheader("AI strategy lifecycle - PAPER only")
    st.caption("Versioned trusted-template proposals and cost-aware historical evaluations. "
               "Historical folds are exploratory. Post-proposal holdouts must be registered "
               "before observation and keep their original window and policy. "
               "Activation needs qualified evidence and explicit authorized approval. "
               "Monitoring never invokes AI, runs evaluations or creates orders.")
    laboratory = _safe(client, "/strategy-lab/proposals", limit=20)
    if laboratory and laboratory["proposals"]:
        _table(views.frame([
            {"strategy_version": p["strategy_version_id"],
             "template": p["specification"]["template"], "timeframe": p["specification"]["timeframe"],
             "state": p["lifecycle"]["state"], "configuration": p["specification"]["parameters"],
             "eligibility_failures": p.get("eligibility", {}).get("failures", []),
             "eligible_for_review": p.get("eligibility", {}).get("eligible_for_review", False)}
            for p in laboratory["proposals"]]))
        st.json(laboratory["proposals"])
        with st.expander("Explicit authorized paper lifecycle action"):
            with st.form("paper_strategy_transition"):
                selected = st.selectbox("Strategy version", laboratory["proposals"],
                                        format_func=lambda p: p["strategy_version_id"])
                target = st.selectbox("Requested state", [
                    "APPROVED_FOR_PAPER", "ACTIVE_FOR_PAPER", "PAUSED", "RETIRED"])
                operator = st.text_input("Operator")
                reason = st.text_area("Review / transition reason")
                acknowledged = st.checkbox("I reviewed the evidence and acknowledge multi-proposal selection bias")
                submitted = st.form_submit_button("Request PAPER state transition")
            if submitted:
                if not operator.strip() or not reason.strip():
                    st.error("Operator and review reason are required.")
                else:
                    try:
                        st.json(client.post(
                            f"/strategy-lab/proposals/{selected['proposal_id']}/transition",
                            {"target": target, "operator": operator.strip(), "reason": reason.strip(),
                             "request_id": uuid4().hex, "acknowledge_selection_bias": acknowledged}))
                    except ApiError as exc:
                        st.error(str(exc))
    else:
        st.info("No strategy proposals recorded.")
    st.subheader("Strategy ranking changes and forward paper measurements")
    ranking = _safe(client, "/paper/strategy-rankings")
    if ranking:
        st.caption("Observational forward results, not causal proof of improvement or profitability.")
        st.caption("Evidence v2 compares exact instrument/version/timeframe outcomes with at least "
                   "30 trades across 10 observation dates and three chronological blocks. "
                   "Unknown regimes are not regime-conditioned evidence. Final holdouts are review-only, "
                   "never selection features. Insufficient evidence preserves the AI preference; "
                   "all compared qualified scores below NO_TRADE cause abstention.")
        _table(views.frame([
            {"assessment": record["assessment_id"], "strategy": item["strategy"],
             "source": item["source"], "sample": item["sample_size"],
             "status": item.get("metrics", {}).get("sample_status", "LEGACY_POLICY"),
             "score": item["conservative_net_return"],
             "profit_factor": item.get("metrics", {}).get("profit_factor"),
             "window_instability": item.get("metrics", {}).get("window_instability"),
             "recommendation": record.get("recommendation", "LEGACY_POLICY")}
            for record in ranking.get("rankings", []) for item in record["evidence"]]))
        st.json(ranking)
    st.subheader("Legacy/backtest strategy performance (separate from paper feedback)")
    _table(views.strategy_performance(
        _safe(client, "/trades", limit=1000) or []))
    perf = _safe(client, "/performance")
    if perf:
        st.json(perf["trades"])
    _prospective_evidence(client)


def _prospective_evidence(client: ApiClient) -> None:
    st.subheader("Prospective evidence and supervised-model readiness")
    st.caption("Read-only persisted observations. No model is trained or promoted here; "
               "fixture data and insufficient samples do not establish predictive improvement.")
    readiness = _safe(client, "/intelligence/prospective/readiness")
    if readiness is not None:
        st.warning(f"Model readiness: {readiness['status']} | {readiness['mode']}")
        _table(views.frame([
            {"feature": name, "missing_decisions": count}
            for name, count in readiness["missing_feature_counts"].items()
        ]), "No missing feature values reported; source/sample checks still apply.")
        st.json(readiness)
    ledger = _safe(client, "/intelligence/prospective/decisions", limit=20)
    if ledger is not None:
        _table(views.frame([
            {key: decision.get(key) for key in (
                "decision_id", "decision_at", "instrument_id", "selected_strategy",
                "timeframe", "feature_schema", "ranking_policy", "source_verification")}
            for decision in ledger["decisions"]
        ]), "No prospective decisions captured.")
        if ledger["decisions"]:
            with st.expander("Frozen decision and collected execution/outcome evidence"):
                selected = st.selectbox(
                    "Prospective decision", ledger["decisions"],
                    format_func=lambda decision: decision["decision_id"])
                observation = _safe(
                    client, f"/intelligence/prospective/decisions/{quote(selected['decision_id'], safe='')}")
                if observation is not None:
                    st.json(observation)


def _news(client: ApiClient, activity: dict[str, Any] | None = None) -> None:
    if activity is not None and activity.get("research") is not None:
        st.subheader("AI assessments used by the selected paper cycle")
        st.caption("Persisted advisory assessments, not risk approvals. Confidence is not calibrated probability.")
        for candidate in activity["research"].get("candidates", []):
            with st.expander(f"Research evidence: {candidate['instrument_id']}"):
                st.json(candidate.get("opportunity") or {
                    "stage": candidate.get("stage"), "error": candidate.get("error")})
                snapshot_id = candidate.get("snapshot_id")
                if snapshot_id:
                    evidence = _safe(client, f"/research/snapshots/{quote(snapshot_id, safe='')}")
                    if evidence is not None:
                        st.json(evidence)
    st.subheader("Stored standalone news events")
    st.caption(
        "These tables contain standalone news research records. Automatic-cycle news "
        "and AI evidence are shown above; older standalone events are not backfilled.")
    _table(views.frame(_safe(client, "/news", limit=100)))
    st.subheader("Stored standalone news analyses")
    st.caption("AI output is research input only; it never places orders.")
    _table(views.frame(_safe(client, "/ai-analyses", limit=100)))


def _risk(client: ApiClient) -> None:
    st.subheader("Risk status")
    risk = _safe(client, "/risk")
    if not risk:
        return
    st.json({"limits": risk["limits"], "current": risk["current"]})
    if risk["disabled_controls"]:
        st.warning(f"Disabled risk controls: {risk['disabled_controls']}")
    st.subheader("Rejections by reason")
    _table(views.rejection_summary(
        risk["recent_decisions"]), "No rejections recorded.")
    st.subheader("Recent risk decisions")
    _table(views.frame(risk["recent_decisions"]))


def _health(health: Any, activity: dict[str, Any] | None = None,
            *, client: ApiClient | None = None) -> None:
    st.subheader("System health")
    if client is not None and isinstance(health, dict) and health.get("upstox_market_data"):
        stream = _safe(client, "/market-data/upstox/status")
        if isinstance(stream, dict) and "connected" in stream:
            st.subheader("Upstox actual-market paper feed")
            connection = "Connected" if stream["connected"] else "Disconnected"
            st.caption(f"{connection} · {len(stream['quotes'])}/{stream['subscribed']} quotes · "
                       f"{stream['reconnects']} reconnects")
            _table(views.frame(stream["quotes"]))
    loop = (activity or {}).get("loop")
    if loop is not None:
        st.subheader("Paper loop and startup recovery")
        st.json(loop)
        capacity = loop.get("monitoring_capacity")
        if capacity is not None:
            st.subheader("US paper data and monitoring capacity")
            if capacity.get("data_kind") == "ACTUAL_MARKET_ONE_MINUTE_BAR":
                stamp = capacity.get("latest_source_timestamp")
                age = capacity.get("latest_source_age_seconds")
                timing = f"{stamp} · observed age {age:.0f}s" if stamp and age is not None else "Awaiting source data"
                st.caption(f"Twelve Data · Actual market one-minute bars · {timing}")
            st.json(capacity)
            if not capacity.get("monitoring_capacity_verified"):
                st.error("US monitoring capacity is not verified. Automatic entries are blocked; "
                         "stop-loss protection is not assured by a running monitor alone.")
            if loop.get("entry_pause_reason"):
                st.warning(f"Automatic entry pause: {loop['entry_pause_reason']}")
        protective = loop.get("protective_monitor")
        if protective is not None:
            st.subheader("Independent protective monitoring")
            st.json(protective)
            st.caption("Latency budget is operational telemetry, not a hard real-time guarantee. "
                       "A stalled provider or execution/database lock can delay protective exits.")
            if protective.get("enabled") and not protective.get("entry_ready"):
                st.error("Protective monitoring/recovery is not ready; new entries are blocked.")
        if loop.get("state") == "STOPPED_AFTER_FAILURES":
            st.error("Automatic entries halted after repeated failures; protective exits remain enabled. "
                     "Resolve failures before restarting the API.")
        if loop.get("last_failure"):
            failure = loop["last_failure"]
            st.error(f"Latest paper-loop failure: {failure.get('reason_code')} during "
                     f"{failure.get('phase')} at {failure.get('at')}. Details are redacted.")
        failures = _safe(client, "/system/events", limit=100) if client is not None else None
        if failures and failures.get("events"):
            recent = [row for row in failures["events"]
                      if row.get("component") == "paper_loop" or row.get("severity") == "ERROR"]
            if recent:
                st.subheader("Persisted system and paper-loop errors")
                _table(views.frame(recent))
        for failure in loop.get("recovery_failures", []):
            st.error(f"Cycle {failure['run_id']}: {failure['error']}")
        if client is not None and loop.get("state") != "DISABLED":
            with st.form("paper_loop_control"):
                st.caption("Pause/resume automatic entries only. Stop/target monitoring and "
                           "end-of-day exits remain enabled. Resuming never clears a kill switch "
                           "or overrides monitoring capacity, quote freshness or risk checks.")
                enabled = st.checkbox("Allow automatic PAPER entries",
                                      value=loop.get("operator_entries_enabled", True))
                operator = st.text_input("Paper session operator")
                reason = st.text_input("Paper session control reason")
                submitted = st.form_submit_button("Apply automatic entry control")
            if submitted:
                if not operator.strip() or not reason.strip():
                    st.error("Operator and reason are required.")
                else:
                    try:
                        result = client.post("/paper/loop/control", {
                            "entries_enabled": enabled, "operator": operator.strip(), "reason": reason.strip()})
                    except ApiError as exc:
                        st.error(str(exc))
                    else:
                        st.json(result)
                        st.rerun()
    if not health:
        st.error("Health report unavailable.")
        return
    st.metric("Status", health["status"])
    if health.get("paper_readiness") is not None:
        st.subheader("Paper execution readiness (not risk approval)")
        st.json(health["paper_readiness"])
    if health.get("execution_data_status") is not None:
        st.subheader("Execution data and selected market session")
        st.json(health["execution_data_status"])
    _table(views.health_checks(health))
    st.json({k: health[k] for k in ("last_market_data_timestamp", "market_data_age_seconds",
                                    "last_successful_order", "error_counts")})
    st.caption(
        "Market-data health tracks validated quotes and freshness-required bars, not all research reads. "
        "Historical research activity does not prove a current executable price. "
        "Missing or stale execution data still blocks new entries.")
    st.json({
        "last_research_data_timestamp": health.get("last_research_data_timestamp"),
        "last_research_data_received_at": health.get("last_research_data_received_at"),
    })


def _audit(client: ApiClient) -> None:
    st.subheader("Audit log")
    audit = _safe(client, "/audit")
    if not audit:
        return
    (st.success if audit["chain_intact"] else st.error)(
        "Audit chain intact" if audit["chain_intact"] else f"Audit chain problems: {audit['problems']}")
    _table(views.frame(audit["entries"]))
