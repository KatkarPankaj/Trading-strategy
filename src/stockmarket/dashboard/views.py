"""Display shaping only: turns API payloads into frames and labels. No trading decisions here."""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

import pandas as pd


def mode_banner(health: Mapping[str, Any] | None) -> tuple[str, str]:
    """(label, level). If the mode cannot be confirmed it is shown as unknown, never assumed to be paper."""
    mode = (health or {}).get("trading_mode")
    if mode == "LIVE":
        return "LIVE MODE", "live"
    if mode == "PAPER":
        return "PAPER MODE", "paper"
    return "MODE UNKNOWN - API UNREACHABLE", "unknown"


def paper_diagnostics_line(diagnostics: Mapping[str, Any]) -> str:
    """One-line status of the latest paper cycle from /paper/diagnostics."""
    cycle = diagnostics.get("last_cycle")
    ledger = diagnostics.get("ledger") or {}
    head = (f"Market: {diagnostics.get('market')} | Mode: {diagnostics.get('selection_mode', 'VALIDATED_ONLY')} | "
            f"Scheduler: {(diagnostics.get('scheduler') or {}).get('state')}")
    if cycle is None:
        return f"{head} | Last cycle: none recorded | Orders/fills: {ledger.get('orders', 0)}/{ledger.get('fills', 0)}"
    freshness = cycle.get("data_freshness") or {}
    age = freshness.get("age_seconds")
    return (
        f"{head} | Last cycle: {cycle.get('last_cycle_at')} ({cycle.get('status')}) | "
        f"Data: {freshness.get('latest_bar_timestamp') or 'not evaluated'}"
        f"{f' ({age:.0f}s old)' if age is not None else ''} | "
        f"Strategy eligibility: {cycle.get('strategy_eligibility')} | "
        f"Rejection: {cycle.get('primary_rejection_reason') or 'none'} | "
        f"Cycle orders/fills: {cycle.get('orders_submitted')}/{cycle.get('orders_with_fills')} | "
        f"Ledger orders/fills: {ledger.get('orders', 0)}/{ledger.get('fills', 0)}")


def frame(rows: Iterable[Mapping[str, Any]] | None) -> pd.DataFrame:
    return pd.DataFrame(list(rows or []))


def _payload(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("payload") or row.get("explanation") or "{}"
    try:
        return json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError):
        return {}


def _signal_outcome(signal: Mapping[str, Any], decision: Mapping[str, Any] | None) -> tuple[str, str]:
    """(execution_outcome, reason): why an actionable signal did or did not become a paper order."""
    if _payload(signal).get("research_only") is True:
        return "RESEARCH_ONLY", "Session study; not order eligible, requires fresh independent entry validation"
    if signal.get("side") not in {"BUY", "SELL", "SHORT", "COVER"}:
        return "ABSTAINED", "HOLD/NO_TRADE is not an entry"
    if decision is None:
        return "NOT_RISK_EVALUATED", "No risk decision recorded for this signal"
    reason = str(decision.get("reason") or "")
    if decision.get("order_id"):
        return "ORDER_CREATED", f"order {decision['order_id']}"
    if decision.get("status") == "APPROVED":
        return "RISK_APPROVED_NO_ORDER", reason or "approved; see Orders for execution checks"
    return "BLOCKED_BY_RISK", reason.split(":", 1)[0] or "REJECTED"


def top_signals(signals: list[dict[str, Any]], limit: int = 20,
                decisions: list[dict[str, Any]] | None = None) -> pd.DataFrame:
    df = frame(signals)
    if df.empty:
        return df
    df["regime"] = [_payload(s).get("regime") for s in signals]
    df["intent"] = [_payload(s).get("intent") or "UNSPECIFIED" for s in signals]
    columns = ["timestamp", "symbol", "strategy", "side", "intent", "confidence", "regime"]
    if decisions is not None:
        latest: dict[str, Mapping[str, Any]] = {}
        for row in sorted(decisions, key=lambda item: str(item.get("timestamp") or "")):
            if row.get("signal_id"):
                latest[str(row["signal_id"])] = row
        outcomes = [_signal_outcome(s, latest.get(str(s.get("signal_id")))) for s in signals]
        df["execution_outcome"] = [item[0] for item in outcomes]
        df["why"] = [item[1] for item in outcomes]
        columns += ["execution_outcome", "why"]
    return df.sort_values(["confidence", "timestamp"], ascending=False, kind="stable").head(limit)[columns]


def regime_counts(signals: list[dict[str, Any]]) -> pd.DataFrame:
    regimes = [_payload(s).get("regime") or "UNKNOWN" for s in signals]
    return pd.Series(regimes, name="signals").value_counts().rename_axis("regime").reset_index() if regimes \
        else pd.DataFrame(columns=["regime", "signals"])


def pnl_curves(snapshots: list[dict[str, Any]]) -> pd.DataFrame:
    df = frame(snapshots)
    if df.empty:
        return df
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    return df.set_index("timestamp")[["equity", "realized_pnl", "unrealized_pnl", "daily_pnl", "drawdown"]]


def strategy_performance(trades: list[dict[str, Any]]) -> pd.DataFrame:
    df = frame(trades)
    if df.empty:
        return df
    grouped = df.groupby("strategy")["net_pnl"]
    out = pd.DataFrame({
        "trades": grouped.count(),
        "net_pnl": grouped.sum(),
        "win_rate": grouped.apply(lambda s: (s > 0).mean()),
        "average_pnl": grouped.mean(),
    })
    return out.reset_index()


def rejection_summary(decisions: list[dict[str, Any]]) -> pd.DataFrame:
    rejected = [d for d in decisions if d.get("status") == "REJECTED"]
    codes = [(d.get("reason") or "UNKNOWN").split(":", 1)[0] for d in rejected]
    return pd.Series(codes, name="count").value_counts().rename_axis("reason_code").reset_index() if codes \
        else pd.DataFrame(columns=["reason_code", "count"])


def health_checks(health: Mapping[str, Any]) -> pd.DataFrame:
    return pd.DataFrame([{"check": name, **detail} for name, detail in (health.get("checks") or {}).items()])


def cycle_candidates(candidates: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for candidate in candidates:
        payload = candidate["payload"]
        generation = payload.get("signal") or {}
        signal = generation.get("signal") or {}
        risk = payload.get("risk") or {}
        order = payload.get("order") or {}
        trace = payload.get("decision_trace") or {}
        rows.append({
            "instrument": candidate["candidate_id"],
            "symbol": trace.get("symbol"),
            "decision_timestamp": trace.get("decision_timestamp"),
            "status": candidate["status"],
            "decision": trace.get("final_status", "LEGACY_TRACE_UNAVAILABLE"),
            "intent": signal.get("intent", "NOT_GENERATED"),
            "strategy": trace.get("strategy") or signal.get("strategy"),
            "strategy_version": trace.get("strategy_version"),
            "rejection_code": trace.get("rejection_code"),
            "strategy_reasons": ", ".join(signal.get("reasons") or []),
            "reason": trace.get("reason") or payload.get("error") or payload.get("research_error")
            or risk.get("reason") or generation.get("reason"),
            "risk_status": risk.get("status", "NOT_EVALUATED"),
            "order_id": order.get("client_order_id"),
            "order_status": order.get("status", "NOT_SUBMITTED"),
        })
    return frame(rows)


def research_candidates(candidates: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for candidate in candidates:
        assessment = (candidate.get("opportunity") or {}).get("assessment") or {}
        rows.append({
            "instrument": candidate["instrument_id"],
            "research_stage": candidate.get("stage"),
            "assessed_at": assessment.get("assessed_at"),
            "strategy": assessment.get("recommended_strategy"),
            "outcome": assessment.get("outcome"),
            "opportunity_score": assessment.get("opportunity_score"),
            "directional_bias": assessment.get("directional_bias"),
            "evidence_quality": assessment.get("evidence_quality"),
            "reason": candidate.get("error") or ", ".join(assessment.get("rejection_reasons") or [])
            or assessment.get("strategy_reason"),
        })
    return frame(rows)
