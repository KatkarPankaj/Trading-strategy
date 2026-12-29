"""Read-only conversational view of the India AI Watch paper account."""

from collections import Counter
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import streamlit as st

from .client import ApiError
from .india_overview import _next_round, _stamp
from ..core.ai.historical_learning import ROOT, annual_learning, watch_study
from ..core.ai.openai_compatible import OpenAICompatibleProvider
from ..core.markets import default_markets
from ..core.security import SecurityError, get_secret

IST = ZoneInfo("Asia/Kolkata")
SCOPE = "IN_REAL_MARKET_UPSTOX_AI_LED_DIRECT_EXPERIMENT_WATCH_V2"
SUGGESTIONS = (
    "Which setups have positive historical expectancy?",
    "Validate today's paper trades and rejected opportunities.",
    "What stocks should I watch tomorrow based on opportunity evidence?",
    "Compare WATCH warm-up and target reachability by strategy.",
    "Give me the top 10 stocks to watch tomorrow.",
    "Why did you not trade today?",
    "Why was CIPLA rejected?",
    "What have you learned from previous trades?",
    "Which strategy is performing best?",
    "How can we improve profitability?",
    "Is the market bullish or bearish?",
    "Are you ready for tomorrow’s trading session?",
)


def _get(client, path, **params):
    try:
        return client.get(path, **params) or {}
    except ApiError:
        return {}


def _local_time(value):
    stamp = _stamp(value)
    return stamp.astimezone(IST).strftime("%d %b %Y %H:%M:%S IST") if stamp else "unavailable"


def _number(value):
    return f"{value:,.2f}" if isinstance(value, (int, float)) else "unavailable"


def _next_session(day):
    calendar = default_markets().get("IN").calendar_for("XNSE")
    return next((day + timedelta(days=offset) for offset in range(1, 8)
                 if calendar.is_trading_day(day + timedelta(days=offset))), None)


def _read_snapshot(path, day, instrument=None):
    """Keep the read transaction short and bind it to the AI Watch ledger."""
    start = datetime.combine(day, time.min, IST).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
        db.execute("BEGIN")
        binding = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' "
                             "ORDER BY seq DESC LIMIT 1").fetchone()
        if not binding or json.loads(binding[0]).get("data_scope") != SCOPE:
            raise ValueError("India AI Watch ledger binding mismatch")
        batches = db.execute(
            "SELECT run_id,payload FROM autonomous_research_runs WHERE status IN ('COMPLETE','PARTIAL') "
            "AND as_of>=? AND as_of<? AND json_extract(payload,'$.shortlist.status')='RESEARCH_COMPLETE' "
            "ORDER BY as_of DESC LIMIT 128", ((start - timedelta(days=4)).isoformat(), end.isoformat())).fetchall()
        orders = db.execute(
            "SELECT side, COUNT(*), SUM(filled_quantity>0) FROM orders WHERE timestamp>=? AND timestamp<? GROUP BY side",
            (start.isoformat(), end.isoformat())).fetchall()
        reasons = db.execute(
            "SELECT json_extract(c.payload,'$.decision_trace.rejection_code'),COUNT(*) "
            "FROM autonomous_paper_cycle_candidates c JOIN autonomous_paper_cycles r USING(run_id) "
            "WHERE r.as_of>=? AND r.as_of<? AND json_type(c.payload,'$.ai_shortlist')='object' "
            "AND json_extract(c.payload,'$.decision_trace.rejection_code') IS NOT NULL GROUP BY 1 "
            "ORDER BY 2 DESC LIMIT 10", (start.isoformat(), end.isoformat())).fetchall()
        decisions = [] if not instrument else db.execute(
            "SELECT c.payload FROM autonomous_paper_cycle_candidates c JOIN autonomous_paper_cycles r USING(run_id) "
            "WHERE c.candidate_id=? AND r.as_of>=? AND r.as_of<? "
            "AND json_type(c.payload,'$.ai_shortlist')='object' ORDER BY c.updated_at DESC LIMIT 6",
            (instrument, start.isoformat(), end.isoformat())).fetchall()
        signals = db.execute(
            "SELECT g.run_id,g.instrument_id,g.payload, "
            "(SELECT r.payload FROM risk_evaluations r WHERE r.generation_id=g.generation_id "
            "ORDER BY r.evaluated_at DESC LIMIT 1) FROM generated_strategy_signals g "
            "WHERE g.strategy_name='ai_plan' AND g.status='SIGNAL_GENERATED' "
            "AND g.generated_at>=? AND g.generated_at<? ORDER BY g.generated_at DESC",
            ((start - timedelta(days=4)).isoformat(), end.isoformat())).fetchall()
    shortlists = [(run, json.loads(payload)["shortlist"]) for run, payload in batches]
    observations = {}
    regimes = {}
    for run, iid, payload, risk in signals:
        generation = json.loads(payload)
        if generation.get("research_only"):
            continue
        signal = generation.get("signal") or {}
        plan = generation.get("ai_shortlist") or {}
        evidence = generation.get("provenance") or {}
        key = (run, iid, plan.get("research_at"))
        observations.setdefault(key, (signal, evidence, json.loads(risk) if risk else {}))
        if signal.get("regime") and evidence.get("data_timestamp"):
            regimes.setdefault(iid, (signal["regime"], evidence["data_timestamp"]))
    return shortlists, orders, reasons, [json.loads(row[0]) for row in decisions], observations, regimes


def question_context(question, symbols, previous):
    query = question.lower()
    tokens = set(re.findall(r"[A-Z][A-Z0-9&-]*", question.upper()))
    symbol = next((name for name in sorted(symbols) if name in tokens), None)
    if (re.search(r"opportunit|excursion|\bmfe\b|\bmae\b|positive.*expectancy|probability.*target|"
                  r"target.*probabilit|time to target|stop.out|evidence.*recommend|worth considering|"
                  r"validat.*trad|stock.*should.*watch|market regime.*setup", query)
            or (previous.get("topic") == "discovery" and
                re.search(r"why|evidence|what about|by hour|by stock|by strategy|regime|volatility|breakout|momentum", query))):
        return "discovery", symbol or (previous.get("symbol") if "IT" in tokens or "that stock" in query else None)
    if (re.search(r"warm[ -]?up|target reach|watch study|historical (?:watch|stop|economics|reward|p&l)|"
                  r"seasonal volume|out.of.sample|volatility.based stop|structure.based stop", query)
            or (previous.get("topic") == "study" and
                re.search(r"by stock|by strategy|by hour|time of day|what about|drawdown|expectancy|profit factor", query))):
        return "study", symbol
    if symbol or (previous.get("symbol") and re.search(r"\b(it|that stock|its|this one)\b", query)):
        return "symbol", symbol or previous["symbol"]
    if re.search(r"learn|improv|profitability|shadow|replay|lesson", query):
        return "learning", None
    if re.search(r"bullish|bearish|regime|market trend", query):
        return "regime", None
    if re.search(r"strategy|strategies|win rate|performing|expectancy", query):
        return "performance", None
    if re.search(r"ready|readiness|portfolio|cash|risk limit|buying power|balance|protection", query):
        return "readiness", None
    if re.search(r"why.*trad|reject|block|today.*(?:order|trade)|(?:order|trade).*today|p&l", query):
        return "activity", None
    if re.search(r"watch|tomorrow|rank|shortlist|buy|recommend|trading plan|next session|\btop\s+\d+", query):
        return "watch", None
    if re.search(r"\bwhy\b|more detail|what about|and the|how so", query):
        return previous.get("topic", "unknown"), previous.get("symbol")
    return "unknown", None


def study_answer(question, symbol):
    report = watch_study()
    if not report:
        return "No completed local WATCH study is available.", {}
    query = question.lower()
    fold = next((f for f in ("validation", "development") if f in query), "test")
    execution = "adverse" if re.search("adverse|higher slippage", query) else "reference"
    by = "symbol" if symbol or "stock" in query else "hour" if re.search("hour|time of day", query) else "strategy"
    summary = report["summary"]
    rows = [r for r in summary if r["fold"] == fold and r["execution"] == execution and r["cohort"] == "all"]
    base = next((r for r in rows if r["candles"] == 21 and r["stop"] == "fixed"), None)
    if not base:
        return "No comparable samples in this split.", {}
    details = [r for r in report["details"] if r["fold"] == fold and r["execution"] == execution
               and r["by"] == by and (not symbol or r["value"] == symbol)]
    passed = [r for r in summary if r["fold"] == fold and r["execution"] == execution
              and r["cohort"] == "passed"]
    max_passed = max((r["n"] for r in passed), default=0)
    message = (f"**Local WATCH study, {fold}, {execution} execution** "
               f"({report['start']} to {report['end']}, historical test from {report['test_start']}). "
               f"This split covers {base.get('sessions', 'unknown')} sessions. "
               f"Across all stocks the 21-candle fixed stop passed {base['passed']} of {base['n']} "
               f"setups at 2:1. The target cleared before the stop on {base['target_first_pct']}% of setups. "
               f"The largest qualifying sample for any one variant was {max_passed}. "
               "Keep the risk gate and validate with forward quotes before changing stops or warm-up. "
               "The seasonal variants compare volume with the same five-minute slot over 20 prior sessions. "
               "These are overlapping long-only simulations, not portfolio returns or AI selections. "
               "All includes rejected setups. Passed applies the stressed ratio. Drawdown uses closed P&L in INR. "
               "The historical test is retrospective. Ask for results by stock, by strategy or by hour (IST).")
    return message, {"Historical and test comparisons": summary, f"{fold} by {by}": details,
                     "Coverage": [report["coverage"]]}


def discovery_answer(question, symbol=None, now=None):
    now = now or datetime.now(IST)
    directory = ROOT / "IN" / "opportunity-v1"
    try:
        historical, latest = [json.loads((directory / name).read_text(encoding="utf8"))
                              for name in ("historical.json", "latest.json")]
    except (OSError, ValueError):
        return "Local opportunity evidence is unavailable.", {}
    if any(r.get("status") != "SHADOW_ONLY" or r.get("market") != "IN"
           or r.get("external_ai_permitted") is not False for r in (historical, latest)):
        return "Unverified research scope.", {}
    q = question.lower()
    paper = latest["paper"]
    if re.search(r"validat.*trad|today.*(?:trade|reject)", q):
        return (f"**{paper['session']}** as of {_local_time(latest['updated_at'])}. "
                f"{paper['fills']} fills, {paper['closed']} closed outcomes, {paper['reconciled']} reconciled "
                f"to fills. Net INR {paper['net_inr']:.2f}. {len(paper['risks'])} risk checks. "
                f"After-close candle review is {latest['close_status']}. Rejected levels are hypothetical.",
                {"Recorded risk checks": paper["risks"], "Paper outcomes": paper["trades"]})
    by = "symbol" if symbol or "by stock" in q else "regime" if "regime" in q else (
        "volatility" if "volatility level" in q else "hour" if "hour" in q else "rule")
    rule = next((key for key in ("momentum", "breakout", "resistance", "volatility_expansion")
                 if key in q.replace(" ", "_")), None)
    rows = [r for r in historical["tables"] + latest["tables"] if r["by"] == by
            and (not symbol or r["value"] == symbol) and (not rule or rule in r["rule"])]
    scenario = "adverse" if "adverse" in q else "reference"
    fold = "development" if "development" in q else "forward" if "forward" in q else "validation"
    selected = [r for r in rows if r["fold"] == fold and r["execution"] == scenario
                and r["cohort"] == "all" and r["n"]]
    message = f"**{fold.title()} · {scenario} execution**. "
    if selected:
        positive = [r for r in selected if r["expectancy"] > 0]
        message += f"{len(positive)} of {len(selected)} groups had positive net expectancy before admission. "
        if len(selected) <= 6:
            for r in selected:
                message += (f"\n\n- {r['rule'].replace('_',' ')} ({r['value'] if by != 'rule' else r['n']}) "
                            f"INR {r['expectancy']:.2f} per setup, target first {r['target_first_pct']}%, "
                            f"stop first {r['stop_first_pct']}%, {r['passed']} passed 2:1.")
    else:
        message += "No matching observations. "
    watch = latest["watch"] if (latest["forward_dates"] and
             latest["forward_dates"][-1] == paper["session"] == str(now.date())) else []
    if symbol:
        watch = [r for r in watch if r["value"] == symbol]
    message += ("\n\nShadow candidates for rechecking " + ", ".join(r["value"] for r in watch[:10])
                if watch else "\n\nNo stock qualifies for a forward-supported watch recommendation in this selection.")
    message += (f" {len(latest['forward_dates'])} complete forward sessions. "
                "Historical membership is approximate. These are overlapping long simulations with modeled fills. "
                "Percentages are observed frequencies. A target hit can still lose money after costs. "
                "The ranking uses development results only. Admission requires stressed 2:1 and independent evidence.")
    return message, {"Shadow ranking and evidence gaps": latest["ranking"], "Watch evidence": watch,
                     "All sized opportunities": [r for r in rows if r["cohort"] == "all"],
                     "Passed stressed 2:1": [r for r in rows if r["cohort"] == "passed"]}


def daily_learning_status(now, root=ROOT):
    folder = root / "IN" / "daily-learning"
    try:
        state = json.loads((folder / "status.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}, {}, None
    latest = {}
    day = state.get("learned_through", "")
    if re.fullmatch(r"d{4}-d{2}-d{2}", day):
        try:
            latest = json.loads((folder / day / "learning.json").read_text(encoding="utf8"))
        except (OSError, ValueError):
            pass
    calendar = default_markets().get("IN").calendar_for("XNSE")
    now = now.astimezone(IST)
    upcoming = next((at for n in range(15) if (d := now.date()+timedelta(days=n)).weekday()<5
                     and (not calendar.is_covered(d) or calendar.is_trading_day(d))
                     for clock in (time(15,40), time(16,5), time(17,10))
                     if (at := datetime.combine(d, clock, IST)) > now), None)
    return state, latest, upcoming


def historical_learning_view():
    st.title("Historical Learning")
    st.caption("Private India shadow study · Five-minute Upstox candles")
    progress, report = annual_learning()
    state, latest, upcoming = daily_learning_status(datetime.now(IST))
    if state:
        st.subheader("Daily updates")
        st.dataframe([{
            "Historical coverage through": state.get("coverage"),
            "Last successful data update (IST)": _local_time(state.get("data_updated")),
            "Last successful learning update (IST)": _local_time(state.get("learning_updated")),
            "Next scheduled check (IST)": upcoming.strftime("%d %b %Y %H:%M") if upcoming else "Unavailable",
        }], hide_index=True, width="stretch")
        st.write(f"Closing report · {state.get('close_session', 'Pending')} · {state.get('close_status','Pending')}")
        status = state.get("status", "Pending")
        started = _stamp(state.get("last_attempt"))
        if status in {"RUNNING", "RETRY_PENDING"} and started and datetime.now(IST)-started > timedelta(minutes=12):
            status = "Interrupted · will resume at the next scheduled check"
        st.write(f"Retry status · {status} · attempt {state.get('attempt',0)} of {state.get('maximum',3)}")
        if state.get("failure"):
            st.caption(f"Last failure · {_local_time(state.get('failure_at'))} · {state['failure']}")
        else:
            st.caption("No failure recorded.")
        if latest:
            st.caption(f"Latest daily study · {latest['session']} · {latest['fold']} · "
                       f"{latest['signals']} signals. Independent modeled outcomes, separate from the annual study.")
            with st.expander("Latest daily learning findings"):
                if latest["metrics"]:
                    st.dataframe(latest["metrics"], hide_index=True, width="stretch")
                else:
                    st.write("No qualifying signals.")
                st.write("Matched strategy slots", latest["selectors"]["matched_strategy_slots"])
    else:
        st.info("No completed daily update has been recorded.")
    with st.expander("Opportunity discovery and forward validation"):
        summary, evidence = discovery_answer("opportunity")
        st.markdown(summary)
        for label, records in evidence.items():
            if records:
                st.caption(label)
                st.dataframe(records, hide_index=True, width="stretch")
    if not progress:
        st.info("The annual study has not started.")
        return
    st.write(progress["status"].replace("_", " ").title())
    if progress.get("reason"):
        st.warning(progress["reason"])
    for done, total, label in (("instruments_completed", "instruments_total", "Historical data"),
                               ("symbols_replayed", "symbols_to_replay", "Strategy replay")):
        if progress.get(total):
            completed = progress.get(done, 0)
            st.progress(completed / progress[total], text=f"{label} · {completed} / {progress[total]}")
    protocol = progress.get("protocol") or {}
    if protocol:
        st.caption(f"Study {protocol['start']} to {protocol['end']} · Test starts {protocol['test_start']}")
    if coverage := progress.get("coverage"):
        with st.expander("Candle coverage by instrument"):
            st.dataframe([{"Symbol": symbol, **row} for symbol, row in coverage.items()],
                         hide_index=True, width="stretch")
    if report:
        st.subheader("After-cost performance")
        for fold, rows in report.get("fold_metrics", {}).items():
            with st.expander(fold.title(), expanded=fold == "test"):
                st.dataframe(rows, hide_index=True, width="stretch") if rows else st.write("No eligible samples.")
        st.subheader("Forward AI comparison")
        comparison = report.get("forward_comparison") or {}
        st.caption(f"{report.get('forward_status', 'unavailable')} · "
                   f"{comparison.get('matched_strategy_slots', 0)} matched strategy slots")
        for selector, rows in comparison.get("metrics", {}).items():
            if rows:
                st.dataframe([{"Selector": selector, **row} for row in rows], hide_index=True, width="stretch")
        st.subheader("Validated findings")
        findings = report.get("validated_findings", [])
        if findings:
            st.json(findings, expanded=False)
        else:
            st.write("No finding currently qualifies for validation.")
        for limitation in report.get("limitations", ()):
            st.caption(limitation)
    if st.button("Refresh historical progress"):
        st.rerun()


def _ranked(shortlists, now, next_session):
    seen = set()
    historical = []
    active = []
    for run, batch in shortlists:
        for row in batch.get("candidates", ()):
            iid = row.get("instrument_id")
            decision = row.get("decision")
            if not iid or iid in seen or decision not in {"WATCH", "BUY", "SHORT", "SELL"}:
                continue
            available = _stamp(batch.get("evaluated_at"))
            expires = _stamp(row.get("expires_at"))
            if not available or available > now or not expires:
                continue
            seen.add(iid)
            if decision == "SELL":
                continue
            record = (run, row, available, expires)
            historical.append(record)
            if expires > now and expires.astimezone(IST).date() >= next_session:
                active.append(record)
    candidates = active or historical
    if not active and candidates:
        latest = max(row[2].astimezone(IST).date() for row in candidates)
        candidates = [row for row in candidates if row[2].astimezone(IST).date() == latest]
    return sorted(candidates, key=lambda row: (-row[2].timestamp(), row[1].get("rank") or 999)), bool(active)


def _plan_row(row, observation, quote):
    signal, evidence, risk = observation
    provenance = risk.get("provenance") or {}
    economics = provenance.get("expected_round_trip_after_costs") or {}
    return {
        "Stock": row.get("symbol") or row["instrument_id"].split(":")[-1],
        "Research rank": row.get("rank"), "Side": row.get("direction") or row.get("decision"),
        "Condition": row.get("condition") or row.get("decision"), "Entry ₹": signal.get("entry_price"),
        "Stop ₹": signal.get("stop_loss"), "Target ₹": signal.get("take_profit"),
        "Stressed net R:R": economics.get("stressed_net_reward_risk"),
        "Risk decision": risk.get("reason"), "Evidence candle": _local_time(evidence.get("data_timestamp")),
        "Recorded candle mark ₹": evidence.get("evaluation_price"),
        "Upstox quote": _local_time(quote.get("timestamp")), "Quote age (s)": quote.get("age_seconds"),
        "Quote blocker": quote.get("blocker"), "Upstox last ₹": quote.get("price"),
    }


def _research_links(sources):
    links = []
    for source in sources:
        url = source.get("url") if isinstance(source, dict) else None
        if not isinstance(url, str):
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme in {"https", "http"} and parts.hostname and not parts.username and not parts.password:
            links.append(f"[{parts.hostname}]({quote(url, safe=':/?&=%#@+;,[]')})")
    return " · ".join(links)


def answer(client, health, ledger, question, previous):
    """Read existing state and produce a response, evidence tables and follow-up context."""
    now = (_stamp(health.get("timestamp")) or datetime.now(IST)).astimezone(IST)
    instruments = _get(client, "/instruments", market="IN")
    symbols = {item["symbol"]: item["instrument_id"] for item in instruments} if isinstance(instruments, list) else {}
    topic, symbol = question_context(question, symbols, previous)
    context = {"topic": topic, "symbol": symbol}
    loop = _get(client, "/paper/loop")
    if loop.get("market") != "IN" or loop.get("trading_mode") != "PAPER":
        return "The India paper worker could not be verified.", {}, context
    if topic == "study":
        message, evidence = study_answer(question, symbol)
        return message, evidence, context
    if topic == "discovery":
        message, evidence = discovery_answer(question, symbol, now)
        return message, evidence, context
    if topic == "unknown":
        return ("I can answer from the local watchlist, decisions, paper ledger and learning reports. "
                "Try a suggested question or name a stock.", {}, context)
    if topic == "readiness":
        market = _get(client, "/markets/status", selected_market="IN")
        feed = _get(client, "/market-data/upstox/status")
        portfolio, risk = _get(client, "/portfolio"), _get(client, "/risk")
        blocker = loop.get("entry_pause_reason")
        protection = (loop.get("protective_monitor") or {}).get("state", "unavailable")
        next_session = _next_session(now.date())
        next_round = _next_round(now, market, loop) if market else None
        message = (f"Paper worker **{loop.get('state', 'unavailable')}**. Protection **{protection}**. "
                   f"Current entry blocker **{blocker or 'none reported'}**. "
                   "The next session still requires fresh quotes and session-specific risk checks.")
        evidence = {"Runtime": [{"Session": market.get("session"), "Upstox connected": feed.get("connected"),
                                 "Cached stream candles": feed.get("stream_candles"),
                                 "Next verified NSE date": next_session.isoformat() if next_session else None,
                                 "Next research round this session": _local_time(next_round.isoformat()) if next_round else None,
                                 "Normal research cadence (min)": loop.get("interval_minutes"),
                                 "Opening orders used": (loop.get("daily_trade_counter") or {}).get("used")}],
                    "Portfolio": [{key: portfolio.get(key) for key in (
                        "base_currency", "cash", "equity", "gross_exposure", "daily_pnl", "capital_allocation")}],
                    "Risk limits": [risk.get("limits") or {}]}
        return message, evidence, context
    if topic in {"learning", "performance"}:
        performance = _get(client, "/paper/strategy-performance")
        learning = performance.get("india_watch_learning") or {}
        rows = [row for row in performance.get("by_strategy", ())
                if row.get("market") == "IN" and row.get("currency") == "INR" and row.get("trade_count")]
        rows = sorted(rows, key=lambda row: row.get("net_pnl") or 0, reverse=True)
        fields = ("strategy_id", "trade_count", "net_pnl", "win_rate", "expectancy",
                  "profit_factor", "max_closed_pnl_drawdown", "sample_status")
        evidence = {"Completed paper trades by strategy": [{field: row.get(field) for field in fields} for row in rows]}
        annual_progress, annual_report = annual_learning()
        evidence["Historical holdout performance"] = (annual_report.get("fold_metrics") or {}).get("test", [])
        if topic == "performance":
            message = (f"**{rows[0]['strategy_id']}** leads the recorded paper sample by net P&L "
                       f"with ₹{_number(rows[0]['net_pnl'])} over {rows[0]['trade_count']} closed trades."
                       if rows else "There are no attributed closed trades to rank.")
            return message, evidence, context
        close = (loop.get("local_learning") or {}).get("latest_close") or {}
        shadow = close.get("local_learning") or {}
        evidence["Shadow comparisons"] = [{"Configuration": key, **value}
                                           for key, value in shadow.get("comparisons", {}).items()]
        evidence["Close report findings"] = shadow.get("findings", [])
        findings = learning.get("findings") or []
        message = (f"**{learning.get('trades_analyzed', 'Unavailable')} paper trades** in the cached learning sample. "
                   f"Sample status **{learning.get('sample_status', 'unavailable')}**.")
        message += "".join(f"\n\n- {item}" for item in findings)
        if close.get("session"):
            message += (f"\n\nClose report for **{close['session']}**. "
                        f"Shadow recommendation **{shadow.get('recommendation', 'unavailable')}**. "
                        "Shadow results use modeled executions.")
        if annual_progress:
            evidence["Validated historical findings"] = annual_report.get("validated_findings", [])
            message += (f"\n\nAnnual historical study **{annual_progress.get('status', 'unavailable')}**. "
                        f"Validated findings **{len(evidence['Validated historical findings'])}**. "
                        f"Forward comparison **{annual_report.get('forward_status', 'pending')}**.")
        _, update, _ = daily_learning_status(now)
        if update:
            message += (f" Daily shadow learning through **{update['session']}** "
                        f"({update['fold']}, {update['signals']} signals).")
            evidence["Latest daily simulated outcomes"] = update["metrics"]
        return message, evidence, context
    try:
        batches, orders, reasons, decisions, observations, regimes = _read_snapshot(
            ledger, now.date(), symbols.get(symbol))
    except (OSError, TypeError, ValueError, sqlite3.Error):
        return "The configured India AI Watch ledger could not be verified or read.", {}, context
    if topic == "activity":
        counts = Counter(row.get("decision") for _, batch in batches
                         if (stamp := _stamp(batch.get("evaluated_at"))) and stamp.astimezone(IST).date() == now.date()
                         for row in batch.get("candidates", ()))
        total_filled = sum(row[2] for row in orders)
        message = (f"**{total_filled} orders with fills** in the paper ledger on {now.date()}. "
                   f"Most frequent recorded candidate blocker **{reasons[0][0] if reasons else 'none recorded'}**. "
                   "Repeated evaluations can contribute more than one event per stock.")
        return message, {"Paper orders": [{"Side": side, "Orders": count, "With fills": filled}
                                          for side, count, filled in orders],
                         "AI recommendations": [{"Action": key, "Count": value} for key, value in counts.items()],
                         "Decision ledger": [{"Reason": key, "Events": value} for key, value in reasons]}, context
    if topic == "regime":
        labels = Counter(label for label, _ in regimes.values())
        evidence = {"Recorded stock regimes": [{"Regime": key, "Stocks": count} for key, count in labels.items()],
                    "Completed candle references": [{"Instrument": key, "Regime": label, "Candle": _local_time(stamp)}
                                                    for key, (label, stamp) in regimes.items()]}
        return ("The ledger has stock-level regime observations. A directional call for the whole market "
                "needs verified index evidence or representative breadth, which is unavailable here."), evidence, context
    feed = _get(client, "/market-data/upstox/status")
    quotes = {row["instrument_id"]: row for row in feed.get("quotes", ())}
    if topic == "symbol":
        fields = ("decision_timestamp", "strategy", "final_status", "rejection_code", "reason")
        evidence = {"Recent strategy and risk decisions": [
            {key: (row.get("decision_trace") or {}).get(key) for key in fields} for row in decisions]}
        if decisions:
            trace = decisions[0].get("decision_trace") or {}
            message = (f"**{symbol}** was last evaluated at {_local_time(trace.get('decision_timestamp'))}. "
                       f"Result **{trace.get('final_status', 'unavailable')}**. {trace.get('reason') or ''}")
            for row in decisions:
                generation = row.get("signal") or {}
                risk = row.get("risk") or {}
                if (generation.get("signal") or {}).get("entry_price"):
                    item = row.get("ai_shortlist") or {}
                    if item.get("instrument_id"):
                        evidence["Most recent priced evaluation"] = [_plan_row(
                            item, (generation["signal"], generation.get("provenance") or {}, risk),
                            quotes.get(symbols.get(symbol), {}))]
                    break
            matching = next((row for _, batch in batches for row in batch.get("candidates", ())
                             if row.get("instrument_id") == symbols.get(symbol)), None)
            if matching:
                rationale = matching.get("rationale") or matching.get("reasoning")
                links = _research_links(matching.get("sources") or [])
                if rationale:
                    message += f"\n\n**Latest saved research.** {rationale}" + (f" · {links}" if links else "")
        else:
            message = f"No saved strategy evaluation for **{symbol}** in today’s India paper session."
        return message, evidence, context
    tomorrow = now.date() + timedelta(days=1)
    next_session = _next_session(now.date())
    future = bool(re.search(r"tomorrow|next session", question.lower()))
    target_day = (next_session or tomorrow) if future else now.date()
    ranked, current = _ranked(batches, now, target_day)
    count = re.search(r"\b(?:top|first)\s+(\d+)\b", question.lower())
    ranked = ranked[:min(25, max(1, int(count[1]))) if count else 10]
    if not ranked:
        return "There is no recent saved shortlist to rank. Fresh scheduled research and executable session evidence are needed.", {}, context
    details = []
    lines = []
    for run, row, available, expires in ranked:
        iid = row["instrument_id"]
        detail = _plan_row(row, observations.get((run, iid, row.get("research_at")), ({}, {}, {})),
                           quotes.get(iid, {}))
        details.append({**detail, "Research published": _local_time(available), "Expires": _local_time(expires)})
        links = _research_links(row.get("sources") or [])
        rationale = row.get("rationale") or row.get("reasoning") or "No saved rationale."
        lines.append(f"- **{detail['Stock']}** · {rationale}" + (f" · {links}" if links else ""))
    heading = ("**Current research watchlist.** Strategy and risk checks still apply."
               if current else "**Prior-session research to recheck.** These saved candidates require fresh validation before an entry.")
    if future:
        heading += (f" Next verified NSE session **{next_session.isoformat()}**." if next_session
                    else " The next NSE session could not be verified in the local calendar.")
    heading += " Recorded levels and reward-to-risk are shown only where the engine evaluated that exact recommendation."
    return heading + "\n\n" + "\n".join(lines), {"Research, levels and freshness": details}, context


def external_explanation(question, key, model):
    provider = OpenAICompatibleProvider("https://api.openai.com/v1", model, key,
                                        max_output_tokens=500)
    raw = provider.complete(
        "Answer as general trading education in JSON with a string field explanation. "
        "You have no access to the trading account, market data or application. "
        "Do not recommend individual trades or claim current market facts.", question)
    return json.loads(raw)["explanation"]


def trading_assistant(client, health):
    st.title("AI Trading Assistant")
    st.caption("India paper account · Read-only · Local answers use no AI credits")
    state = st.session_state.setdefault("india_assistant_chat", {"messages": [], "context": {}})
    suggested = None
    with st.expander("Suggested questions", expanded=not state["messages"]):
        columns = st.columns(2)
        for index, prompt in enumerate(SUGGESTIONS):
            if columns[index % 2].button(prompt, key=f"india_chat_suggest_{index}", width="stretch"):
                suggested = prompt
    for message in state["messages"]:
        with st.chat_message(message["role"]):
            st.markdown(message["text"])
            for caption, data in message.get("evidence", {}).items():
                if data:
                    with st.expander(caption):
                        if any(isinstance(value, (dict, list)) for row in data for value in row.values()):
                            st.json(data, expanded=False)
                        else:
                            st.dataframe(data, hide_index=True, width="stretch")
    question = st.chat_input("Ask about India paper trading", max_chars=1000) or suggested
    if question:
        question = question.strip()
        if not question:
            return
        state.pop("external", None)
        reply, evidence, context = answer(client, health, os.environ.get("INDIA_DASHBOARD_LEDGER"),
                                          question, state["context"])
        state["context"] = context
        state["messages"] += [{"role": "user", "text": question},
                              {"role": "assistant", "text": reply, "evidence": evidence}]
        state["messages"] = state["messages"][-40:]
        state["external"] = question
        st.rerun()
    if pending := state.get("external"):
        try:
            key = get_secret("INDIA_ASSISTANT_OPENAI_API_KEY", required=False) or get_secret(
                "OPENAI_API_KEY", required=False)
        except SecurityError:
            key = None
        model = os.environ.get("INDIA_ASSISTANT_OPENAI_MODEL")
        if key and model:
            st.caption("Optional external explanation consumes AI credits. Only the question below is sent to OpenAI.")
            st.code(pending, language="text")
            if st.button("Approve one external AI call", key="india_chat_external_approve"):
                state.pop("external", None)
                try:
                    explanation = external_explanation(pending, key, model)
                    reply = f"**External AI · General explanation**\n\n{explanation}"
                except Exception:
                    reply = "The approved external AI request failed."
                state["messages"].append({"role": "assistant", "text": reply})
                st.rerun()
        else:
            st.caption("Optional external AI is disabled. Local answers remain available.")
