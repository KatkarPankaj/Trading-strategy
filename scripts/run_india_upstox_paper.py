"""Launch the isolated, strictly paper-only India Upstox evaluation."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.india_paper_worker_profiles import ROOT, launch_environment, online, read_profile


def environment():
    env = launch_environment(read_profile(8004))
    for key in list(env):
        if key.startswith(("INDIA_KITE_", "INDIA_NIFTY50_CONSTITUENTS", "KITE_")):
            del env[key]
    master = ROOT / "config/instruments_india_upstox_nifty50.json"
    raw = master.read_bytes()
    if sha256(raw).hexdigest() != "33e521b728e9f750d08da2f7dcdc642adb25be51d19d7cf7adeb3e89cba1abf5":
        raise RuntimeError("Reviewed Upstox instrument mapping has changed")
    symbols = [f"XNSE:{row['symbol']}" for row in json.loads(raw)]
    env.update(
        TRADING_MODE="paper", INDIA_EXECUTION_MODE="PAPER", INDIA_REAL_MARKET_PAPER="true",
        INDIA_SYNTHETIC_PAPER="false", INDIA_SYNTHETIC_PAPER_SHORTS="false",
        ENABLE_LIVE_TRADING="false", LIVE_TRADING_ENABLED="false", LIVE_AUTO_ENABLED="false",
        KITE_BROKER_ENABLED="false", INDIA_LIVE_ENTRIES_PAUSED="true",
        DATA_PROVIDER="upstox", UPSTOX_ANALYTICS_TOKEN_FILE=str(ROOT / "secrets/upstockssecret.txt"),
        INDIA_UPSTOX_MAPPING_SHA256=sha256(raw).hexdigest(),
        AUTO_MIGRATE="true", INSTRUMENT_MASTER_FILE=str(master), PAPER_STARTING_CASH="100000",
        PAPER_CODEX_TIMEOUT_SECONDS="240", PAPER_MONITOR_INTERVAL_SECONDS="5",
        SCANNER_UNIVERSES=json.dumps([{"universe_id":"IN_NIFTY50", "name":"Nifty 50 Upstox",
                                      "markets":["IN"], "asset_classes":["EQUITY"], "instrument_ids":symbols}]),
    )
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=("check", "api", "dashboard"))
    parser.add_argument("--dashboard-port", type=int, choices=(8504, 8506))
    parser.add_argument("--ai-led", action="store_true")
    parser.add_argument("--research-assistant", action="store_true")
    parser.add_argument("--direct-decisions", action="store_true")
    parser.add_argument("--conditional-watch", action="store_true")
    args = parser.parse_args()
    env = environment()
    folder = ROOT / "outputs/india-upstox-paper"
    api_port = 8006
    if args.research_assistant and not args.ai_led:
        parser.error("--research-assistant requires --ai-led")
    if args.direct_decisions and not args.research_assistant:
        parser.error("--direct-decisions requires --research-assistant")
    if args.conditional_watch and not args.direct_decisions:
        parser.error("--conditional-watch requires --direct-decisions")
    if args.ai_led:
        if args.dashboard_port:
            parser.error("The AI-led account has a dedicated dashboard on port 8507")
        api_port = 8007
        folder = ROOT / "outputs/india-ai-led-paper"
        env["AI_LED_PAPER"] = "true"
        if args.research_assistant:
            env.update(
                INDIA_RESEARCH_ASSISTANT="true", PAPER_AUTO_LOOP_TOP_N="5",
                INDIA_SYNTHETIC_PAPER_DAILY_LOSS_INR="2000",
                PAPER_AUTO_LOOP_INTERVAL_MINUTES="15", MAX_TRADES_PER_DAY="10",
                MAX_OPEN_POSITIONS=os.getenv("INDIA_RESEARCH_ASSISTANT_MAX_POSITIONS", "3"),
                INDIA_RESEARCH_ASSISTANT_RESERVE_PCT=os.getenv("INDIA_RESEARCH_ASSISTANT_RESERVE_PCT", "0.05"),
            )
        elif model := os.environ.get("INDIA_AI_LED_OLLAMA_SHADOW_MODEL", "").strip():
            env["INDIA_AI_LED_OLLAMA_SHADOW_MODEL"] = model
        if args.direct_decisions:
            folder = ROOT / "outputs/india-ai-direct-paper"
            env.update(INDIA_DIRECT_PAPER_DECISIONS="true", MAX_LEVERAGE="1.0",
                       INDIA_DIRECT_PAPER_ENTRIES=os.getenv("INDIA_DIRECT_PAPER_ENTRIES", "false"))
            for name in ("INDIA_PAPER_FALLBACK_TARGET_R", "INDIA_PAPER_PARTIAL_PROFIT_FRACTION"):
                if name in os.environ:
                    env[name] = os.environ[name]
        if args.conditional_watch:
            folder = ROOT / "outputs/india-ai-watch-paper-v2"
            env.update(INDIA_CONDITIONAL_WATCH="true", PAPER_AUTO_LOOP_TOP_N="25")
            if (ROOT / "config/india-daily-learning.json").is_file():
                env["INDIA_SCHEDULED_CLOSE"] = "true"
    if args.service == "check":
        from stockmarket.api.bootstrap import build_context
        from stockmarket.core.settings import load_settings

        with TemporaryDirectory(prefix="india-upstox-preflight-") as tmp:
            env["DATABASE_URL"] = "sqlite:///" + Path(tmp, "check.db").as_posix()
            ctx = build_context(load_settings(env), env)
            try:
                assert ctx.mode == "PAPER" and ctx.live is None and len(ctx.instruments) == 50
                assert ctx.market_data.name == "upstox"
                assert (set(ctx.signal_generation.strategies) == {"ai_plan"} if args.ai_led
                        else len(ctx.signal_generation.strategies) == 4)
                assert ctx.paper_loop.progressive_india_research
                assert not ctx.autonomous_research.codex_shortlist.use_paper_learning
                assert ctx.trade_proposals.minimum_net_reward_risk >= .5
                assert ctx.trade_proposals.reward_risk_metric == "stressed_net_reward_risk"
                print("India Upstox paper configuration validated")
            finally:
                ctx.market_data.close()
                ctx.worker_lease.close()
                ctx.store.db.close()
        return
    port = api_port if args.service == "api" else 8507 if args.ai_led else args.dashboard_port or 8504
    if online(port):
        raise RuntimeError(f"Port {port} already has a listener")
    folder.mkdir(parents=True, exist_ok=True)
    if args.service == "api":
        from uvicorn import run

        env["DATABASE_URL"] = "sqlite:///" + (folder / "paper.db").as_posix()
        os.environ.clear()
        os.environ.update(env)
        run("stockmarket.api.bootstrap:create_app_from_env", factory=True, host="127.0.0.1", port=port)
    else:
        import sys
        from streamlit.web.cli import main as streamlit

        env.pop("UPSTOX_ANALYTICS_TOKEN_FILE", None)
        env.update(API_BASE_URL=f"http://127.0.0.1:{api_port}", API_BASE_URL_IN=f"http://127.0.0.1:{api_port}",
                   INDIA_MARKET_AUDIT_DIR=str(folder / "market-audit"),
                   INDIA_DASHBOARD_LEDGER=str(folder / "paper.db"))
        os.environ.update(env)
        sys.argv = ["streamlit", "run", "dashboard_app.py", "--server.address", "127.0.0.1",
                    "--server.port", str(port), "--server.headless", "true"]
        streamlit()


if __name__ == "__main__":
    main()
