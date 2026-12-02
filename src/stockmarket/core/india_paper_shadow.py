"""Synthetic end-of-session observations, kept outside the execution ledger."""

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo

from .data.provider import DataProviderError
from .india_charges import estimate_cnc_leg
from .strategies.orb_vwap import OrbVwapConfig


def paper_session_facts(store, day):
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    bounds = (start.astimezone(timezone.utc).isoformat(),
              (start + timedelta(days=1)).astimezone(timezone.utc).isoformat())
    with store.db.read_snapshot():
        fills = store.db.query(
            "SELECT COUNT(*) AS fills, COALESCE(SUM(fee), 0) AS fees, "
            "COALESCE(SUM(realized_pnl), 0) AS gross FROM fills WHERE timestamp >= ? AND timestamp < ?", bounds)[0]
        trades = store.db.query(
            "SELECT COUNT(*) AS n FROM paper_outcomes WHERE closed_at >= ? AND closed_at < ?", bounds)[0]["n"]
        rows = store.db.query("""
            SELECT c.status, COUNT(*) AS n FROM autonomous_paper_cycle_candidates c
            JOIN autonomous_paper_cycles r USING (run_id)
            WHERE r.universe_id = 'IN_NIFTY50' AND r.as_of >= ? AND r.as_of < ?
            GROUP BY c.status
            """, bounds)
        failures = store.db.query("""
            SELECT COUNT(*) AS n FROM autonomous_paper_cycle_events e
            JOIN autonomous_paper_cycles r USING (run_id)
            WHERE r.universe_id = 'IN_NIFTY50' AND e.event_type = 'CANDIDATE_FAILED'
            AND e.timestamp >= ? AND e.timestamp < ?
            """, bounds)[0]["n"]
    return {"fills": fills["fills"], "completed_trades": trades,
            "charges_inr": round(fills["fees"], 2),
            "realized_net_inr": round(fills["gross"] - fills["fees"], 2),
            "strategy_holds": sum(row["n"] for row in rows if row["status"] == "NON_ACTIONABLE"),
            "research_rejections": sum(row["n"] for row in rows if row["status"] == "RESEARCH_REJECTED"),
            "candidate_processing_errors": failures}


class IndiaPaperShadow:
    def __init__(self, *, audit, provider, instruments, analyst, slippage_bps, clock, session_facts=None):
        self.audit = audit
        self.provider = provider
        self.instruments = instruments
        self.analyst = analyst
        self.slippage = slippage_bps / 10_000
        self.clock = clock
        self.session_facts = session_facts
        self.config = OrbVwapConfig()
        self.day = None
        self.rows = {}
        self.bucket = None
        self.summary = None
        self.close_claimed = False

    def observe(self, now, *, regular, close_at, progress):
        day = now.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
        entity = f"india-synthetic-shadow-{day}"
        if self.day != day:
            self.day, self.rows, self.bucket, self.summary = day, {}, None, None
            self.close_claimed = False
            for event in self.audit.entries(entity):
                payload = json.loads(event["payload"])
                if event["action"] == "INDIA_SHADOW_SAMPLE":
                    self.bucket, self.rows = payload["bucket"], payload["rows"]
                elif event["action"] == "INDIA_SHADOW_CLOSE_STARTED":
                    self.close_claimed = True
                elif event["action"] == "INDIA_SHADOW_SUMMARY":
                    self.summary = payload
                elif event["action"] == "INDIA_SHADOW_LEARNING_SUPERSEDED" and self.summary:
                    self.summary = {**self.summary, "learning_status": "SUPERSEDED", "learning": None}
        if regular:
            bucket = 2 * (int(now.timestamp()) // 300) + int(close_at - now <= timedelta(minutes=1))
            if self.bucket == bucket:
                return
            self._sample(now, progress)
            self.audit.append("paper-shadow", "INDIA_SHADOW_SAMPLE", "india_shadow", entity,
                              {"bucket": bucket, "rows": self.rows}, timestamp=now)
            self.bucket = bucket
        elif now >= close_at and self.rows and not self.close_claimed:
            self.close_claimed = True
            self.audit.append("paper-shadow", "INDIA_SHADOW_CLOSE_STARTED", "india_shadow", entity,
                              timestamp=now)
            self.summary = self._summarize()
            self.audit.append("paper-shadow", "INDIA_SHADOW_SUMMARY", "india_shadow", entity,
                              self.summary, timestamp=now)

    def _sample(self, now, progress):
        rankings = progress.get("rankings", {})
        decisions = progress.get("decisions", {})
        for instrument in self.instruments.values():
            identity = instrument.instrument_id
            try:
                quote = self.provider.get_quote(instrument)
            except DataProviderError:
                continue
            price = quote.price
            if not isfinite(price) or price <= 0 or not (
                    timedelta(0) <= self.clock() - quote.timestamp <= timedelta(minutes=1)):
                continue
            observation = {"timestamp": quote.timestamp.isoformat(), "price": price,
                           "rank": rankings.get(identity), "decision": decisions.get(identity)
                           or {"status": "SHORTLISTED" if identity in rankings else "NOT_SHORTLISTED"}}
            row = self.rows.get(identity)
            if row is None:
                self.rows[identity] = {"initial": observation, "last": observation, "count": 1}
                if observation["rank"] is not None or identity in decisions:
                    self.rows[identity]["first_assessment"] = observation
                continue
            row["last"] = observation
            row["count"] += 1
            if observation["rank"] is not None or identity in decisions:
                row.setdefault("first_assessment", observation)
            if "entry" not in row:
                entry = price * (1 + self.slippage)
                quantity = int(5000 / entry)
                if quantity < 1:
                    continue
                row.update(entry=entry, entry_at=observation["timestamp"], quantity=quantity,
                           target=entry * (1 + self.config.take_profit_pct),
                           stop=entry * (1 - self.config.stop_loss_pct), mfe_pct=0.0, mae_pct=0.0)
            move = (price / row["entry"] - 1) * 100
            row["mfe_pct"] = max(row["mfe_pct"], move)
            row["mae_pct"] = min(row["mae_pct"], move)
            if "exit" not in row and (price <= row["stop"] or price >= row["target"]):
                row["exit"] = {"price": price, "at": observation["timestamp"],
                               "reason": "STOP_OBSERVED" if price <= row["stop"] else "TARGET_OBSERVED"}

    def _summarize(self):
        rows = []
        for symbol, row in self.rows.items():
            latest = row["last"]
            item = {"symbol": symbol, "initial": row["initial"], "last_observed": latest,
                    "first_assessment": row.get("first_assessment"),
                    "samples": row["count"], "hypothetical_net_pnl": None}
            if "entry" in row:
                exit_ = row.get("exit") or {"price": latest["price"], "at": latest["timestamp"],
                                            "reason": "LAST_OBSERVED"}
                sell = exit_["price"] * (1 - self.slippage)
                qty, buy = row["quantity"], row["entry"]
                fees = (estimate_cnc_leg(qty, buy, sell=False, delivery=False, conservative=False)
                        + estimate_cnc_leg(qty, sell, sell=True, delivery=False, conservative=False))
                item.update(entry=buy, exit=exit_, mfe_pct=row["mfe_pct"], mae_pct=row["mae_pct"],
                            hypothetical_net_pnl=round((sell - buy) * qty - fees, 2))
            rows.append(item)
        data = {"source": "SYNTHETIC_SOFTWARE_TEST_ONLY", "session": self.day, "rows": rows,
                "limits": "Uses next observed sample, assumed slippage and same-day CNC fees. "
                          "Sampled prices can miss intrabar events. Last observation is not an official close."}
        outcomes = [item for item in rows if item["hypothetical_net_pnl"] is not None]
        reasons = Counter(
            json.loads(event["payload"])["reason"]
            for event in self.audit.entries(f"india-synthetic-shadow-{self.day}")
            if event["action"] == "INDIA_PAPER_ENTRY_REVALIDATION")
        if reasons:
            data["entry_revalidation"] = dict(reasons)
        data["counts"] = {"observed": len(rows), "hypothetical_outcomes": len(outcomes),
                          "positive": sum(item["hypothetical_net_pnl"] > 0 for item in outcomes),
                          "negative": sum(item["hypothetical_net_pnl"] < 0 for item in outcomes),
                          "targets": sum(item["exit"]["reason"] == "TARGET_OBSERVED" for item in outcomes),
                          "stops": sum(item["exit"]["reason"] == "STOP_OBSERVED" for item in outcomes)}
        facts = self.session_facts(self.day) if self.session_facts is not None else None
        data["ledger_facts"] = facts
        data["learning_version"] = "ledger-grounded-v1"
        observations = {
            "REVIEW_DATA_QUALITY": "Review rejected price and evidence inputs against their source.",
            "REVIEW_SELECTION": "Compare shortlist decisions with sampled shadow results and strategy decisions.",
            "REVIEW_SAMPLING": "Review sample cadence and compare hypothetical assumptions with fill records.",
        }
        suggestions = []
        try:
            evidence = []
            for item in rows:
                assessment = item["first_assessment"] or item["initial"]
                rank = assessment.get("rank") or {}
                evidence.append((item["symbol"], rank.get("rank"), assessment["decision"]["status"],
                                 item["hypothetical_net_pnl"], item.get("exit", {}).get("reason")))
            input_data = {"observation_fields": ["symbol", "rank", "decision", "net_inr", "exit"],
                          "observations": evidence, "entry_revalidation": dict(reasons),
                          "ledger_facts": facts, "shadow_counts": data["counts"]}
            result = self.analyst.analyze("research_note", json.dumps(input_data, separators=(",", ":")), context={
                "purpose": "Software validation only. Select relevant review codes into supporting_points. "
                           "Only these codes will be accepted. Do not suggest trading changes.",
                "review_codes": observations})
            data["learning_status"] = "COMPLETE" if result.ok else "AI_UNAVAILABLE"
            if result.ok:
                suggestions = list(dict.fromkeys(
                    observations[code] for code in result.output.supporting_points if code in observations))
        except Exception:
            data["learning_status"] = "AI_UNAVAILABLE"
        counts = data["counts"]
        data["learning"] = {
            "title": "Synthetic session observations",
            "thesis": (f"{counts['hypothetical_outcomes']} independent shadow outcomes, "
                       f"{counts['targets']} sampled targets and {counts['stops']} sampled stops."),
            "supporting_points": ([
                f"Executed paper ledger: {facts['completed_trades']} completed trades, "
                f"{facts['fills']} fills, INR {facts['realized_net_inr']:.2f} realized net.",
                f"{facts['strategy_holds']} strategy holds, {facts['research_rejections']} research "
                f"rejection rows and {facts['candidate_processing_errors']} candidate processing errors.",
            ] if facts is not None else ["No executed-paper ledger statistics were supplied."]) + suggestions,
            "counterpoints": ["Shadow outcomes are hypothetical software-testing observations."],
        }
        return data

    def prior_learning(self):
        event = self.audit.latest(("INDIA_SHADOW_SUMMARY", "INDIA_SHADOW_LEARNING_SUPERSEDED"))
        if event is None:
            return None
        if event["action"] != "INDIA_SHADOW_SUMMARY":
            return None
        result = json.loads(event["payload"])
        if (result.get("source") == "SYNTHETIC_SOFTWARE_TEST_ONLY"
                and result.get("learning_version") == "ledger-grounded-v1"
                and result.get("ledger_facts") is not None):
            return {"source": result["source"], "session": result["session"],
                    "learning": result.get("learning")}
        return None
