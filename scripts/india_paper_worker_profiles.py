"""Validate and operate the two captured India paper-worker profiles."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, time, timedelta
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from stockmarket.api.bootstrap import build_context, create_app
from stockmarket.core.ai.market_audit_learning import audit_learning_receipt
from stockmarket.core.settings import load_settings

ROOT = Path(__file__).resolve().parent.parent
IST = ZoneInfo("Asia/Kolkata")
ARTIFACTS = ROOT / "outputs" / "india-market-audit"
WORKERS = (8002, 8004)
STRATEGIES = {"orb_vwap", "india_momentum", "india_trend_pullback", "india_range_reversion"}
EXPECTED = {
    "TRADING_MODE": "paper", "MARKETS": "IN", "BASE_CURRENCY": "INR", "DATA_PROVIDER": "mock",
    "INDIA_SYNTHETIC_PAPER": "true", "INDIA_PAPER_MULTI_STRATEGY": "true",
    "PAPER_STARTING_CASH": "100000", "PAPER_EXECUTION_MARKET": "IN",
    "MAX_OPEN_POSITIONS": "3", "MAX_TRADES_PER_DAY": "10", "PAPER_AUTO_LOOP_UNIVERSE": "IN_NIFTY50",
    "INDIA_SYNTHETIC_PAPER_DAILY_LOSS_INR": "2000", "INDIA_SYNTHETIC_PAPER_CUMULATIVE_LOSS_INR": "2000",
    "ENABLE_LIVE_TRADING": "false", "LIVE_TRADING_ENABLED": "false", "LIVE_AUTO_ENABLED": "false",
    "INDIA_EXECUTION_MODE": "PAPER", "INDIA_LIVE_ENTRIES_PAUSED": "true",
    "INDIA_LOCAL_PRODUCTION": "false", "PAPER_AUTO_LOOP": "true",
    "KITE_BROKER_ENABLED": "false", "AUTO_MIGRATE": "false",
}
OS_ENV = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "TEMP", "TMP", "COMSPEC",
          "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "USERNAME", "COMPUTERNAME",
          "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}


def read_profile(port):
    path = ROOT / "config" / f"india-paper-worker-{port}.json"
    profile = json.loads(path.read_text(encoding="utf-8"))
    if profile["port"] != port or Path(profile["working_directory"]).resolve() != ROOT:
        raise RuntimeError("Profile port or working directory mismatch")
    expected_args = ["-m", "uvicorn", "stockmarket.api.bootstrap:create_app_from_env", "--factory",
                     "--host", "127.0.0.1", "--port", str(port), "--workers", "1"]
    if profile["arguments"] != expected_args:
        raise RuntimeError("Unexpected API startup arguments")
    if Path(profile["python_launcher"]).resolve() != (ROOT / ".venv-dev/Scripts/python.exe").resolve():
        raise RuntimeError("Profile Python executable mismatch")
    if not Path(profile["python_launcher"]).is_file():
        raise RuntimeError("Profile virtual environment executable is missing")
    environment = profile["environment"]
    for key, value in EXPECTED.items():
        if environment.get(key) != value:
            raise RuntimeError(f"Paper invariant differs: {key}")
    for name, value in environment.items():
        if name in {"AI_CONTEXT_WINDOW_TOKENS", "AI_MAX_OUTPUT_TOKENS", "AI_TOKEN_BUDGET"} and value.isdigit():
            continue
        if re.search(r"TOKEN|PASSWORD|SECRET|ACCESS_KEY|API_KEY|CREDENTIAL", name) and value:
            if not name.endswith("_FILE") or not (ROOT / value).is_file():
                raise RuntimeError(f"Missing or unsupported credential reference: {name}")
    expected_db = (Path(os.environ["TEMP"]) / "india-synthetic-paper-100k-20261204-104651"
                   / "paper-experimental.db") if port == 8002 else ROOT / "outputs/india-multi-strategy-evaluation.db"
    from_url = ROOT / environment["DATABASE_URL"].removeprefix("sqlite:///")
    if not (from_url.resolve() == Path(profile["database_path"]).resolve() == expected_db.resolve()):
        raise RuntimeError("Profile cannot be tied to the expected paper ledger")
    if not expected_db.is_file():
        raise RuntimeError("Paper ledger is missing")
    dashboard = profile["dashboard"]
    if (Path(dashboard["working_directory"]).resolve() != ROOT
            or profile["dashboard_port"] != (8502 if port == 8002 else 8504)):
        raise RuntimeError("Dashboard working directory or port differs from the captured profile")
    dashboard_env = dashboard["environment"]
    api_url = f"http://127.0.0.1:{port}"
    if (dashboard_env.get("API_BASE_URL_IN") != api_url
            or dashboard_env.get("API_BASE_URL", api_url) != api_url
            or dashboard_env.get("API_TOKEN_FILE") != environment["API_TOKEN_FILE"]
            or (ROOT / dashboard_env["INDIA_DASHBOARD_LEDGER"]).resolve() != expected_db.resolve()):
        raise RuntimeError("Dashboard API, credential reference or ledger mapping differs from the worker")
    return profile


def launch_environment(profile):
    env = {**{key: os.environ[key] for key in OS_ENV if key in os.environ}, **profile["environment"]}
    if env.get("PAPER_SHORTLIST_PROVIDER") == "codex_subscription":
        for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "AI_API_KEY", "AI_API_KEY_FILE"):
            env.pop(name, None)
    return env


def database(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def ledger_state(profile):
    with closing(database(profile["database_path"])) as db:
        db.execute("BEGIN")
        digest = {}
        for table, order in (("fills", "fill_id"), ("trades", "trade_id"),
                             ("paper_outcomes", "outcome_id")):
            rows = db.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()
            digest[table] = {"count": len(rows), "sha256": sha256(repr(rows).encode()).hexdigest()}
        binding = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND' "
                             "ORDER BY seq LIMIT 1").fetchone()
        if not binding:
            raise RuntimeError("Paper account has no persisted identity binding")
        identity = json.loads(binding[0])
        if identity.get("market") != "IN" or identity.get("base_currency") != "INR" or identity.get("starting_cash") != 100000:
            raise RuntimeError("Unexpected persisted paper account identity")
        return {"identity": identity, "history": digest, "positions": db.execute(
            "SELECT count(*) FROM positions WHERE quantity<>0").fetchone()[0], "reservations": db.execute(
            "SELECT count(*) FROM execution_reservations").fetchone()[0],
                "persisted_open_orders": db.execute(
                    "SELECT count(*) FROM orders WHERE status IN "
                    "('NEW','VALIDATED','SUBMITTED','ACCEPTED','PARTIALLY_FILLED','CANCEL_PENDING')").fetchone()[0]}


def request(profile, endpoint):
    token = (ROOT / profile["environment"]["API_TOKEN_FILE"]).read_text(encoding="utf-8-sig").strip()
    connection = HTTPConnection("127.0.0.1", profile["port"], timeout=5)
    try:
        connection.request("GET", endpoint, headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"{endpoint} returned HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def current(profile, *, require_closed=False):
    portfolio = request(profile, "/portfolio")
    positions = request(profile, "/positions")
    orders = request(profile, "/orders?open_only=true")
    loop = request(profile, "/paper/loop")
    recovery = request(profile, "/recovery")
    strategy = request(profile, "/paper/strategy-performance")
    state = ledger_state(profile)
    if portfolio.get("trading_mode") != "PAPER" or positions.get("trading_mode") != "PAPER":
        raise RuntimeError("Endpoint is outside paper mode")
    if set(strategy.get("active_strategies") or []) != STRATEGIES:
        raise RuntimeError("Unexpected active strategy set")
    if loop.get("interval_minutes") != 15:
        raise RuntimeError("Unexpected loop timing")
    allocation = portfolio.get("capital_allocation") or {}
    guard = {"allocated_investment_capital_inr": 100000, "cash_reserve_inr": 5000,
             "maximum_concurrent_positions": 3, "maximum_investment_per_trade_inr": 31666.66}
    if any(allocation.get(name) != value for name, value in guard.items()):
        raise RuntimeError("Unexpected served allocation")
    protection = loop.get("protective_monitor") or {}
    if require_closed and (positions.get("positions") or state["positions"] or orders or state["reservations"]
                           or state["persisted_open_orders"]
                           or recovery.get("halted") is not False or protection.get("state") != "HEALTHY"
                           or not protection.get("recovery_complete")):
        raise RuntimeError("Paper ledger is not flat, reconciled and healthy")
    state.update(cash=portfolio["cash"], equity=portfolio["equity"], protection=protection.get("state"),
                 open_orders=len(orders), interval_minutes=loop["interval_minutes"],
                 active_strategies=sorted(STRATEGIES), recovery_halted=recovery.get("halted"),
                 runtime_checks=loop.get("runtime_checks"), entry_pause_reason=loop.get("entry_pause_reason"),
                 daily_trade_counter=loop.get("daily_trade_counter"))
    return state


def validate_clone(profile):
    original = ledger_state(profile)
    with TemporaryDirectory(prefix=f"india-profile-{profile['port']}-") as folder:
        clone = Path(folder) / "dry-run-paper.db"
        with closing(database(profile["database_path"])) as source, closing(sqlite3.connect(clone)) as destination:
            source.backup(destination)
        env = launch_environment(profile)
        env["DATABASE_URL"] = f"sqlite:///{clone.as_posix()}"
        settings = load_settings(env)
        ctx = build_context(settings, env)
        try:
            if ctx.mode != "PAPER" or ctx.live is not None or ctx.paper_loop is None:
                raise RuntimeError("Cloned configuration did not resolve to a paper worker")
            app = create_app(ctx)
            names = {route.path for route in app.routes}
            if not {"/paper/loop", "/paper/outcomes", "/paper/strategy-performance", "/health"} <= names:
                raise RuntimeError("Paper factory is missing required routes")
            info = ctx.paper_loop.settings
            if info.universe_id != "IN_NIFTY50" or info.interval_minutes != 15 or info.market != "IN":
                raise RuntimeError("Cloned schedule or universe does not match")
            if not STRATEGIES <= set(ctx.signal_generation.strategies):
                raise RuntimeError("Cloned strategy set is incomplete")
            now = datetime.now(IST)
            receipt = audit_learning_receipt(now)
            if env.get("PAPER_SHORTLIST_PROVIDER") == "codex_subscription":
                if ctx.autonomous_research.codex_shortlist is None:
                    raise RuntimeError("Cloned research is missing the subscription provider")
            else:
                if ctx.autonomous_research.india_web_capital_context is None:
                    raise RuntimeError("Cloned research is missing the AI learning context")
                context = ctx.autonomous_research.india_web_capital_context(now)
                if context.get("audit_learning_receipt") != receipt:
                    raise RuntimeError("Cloned AI learning receipt does not match current validated learning")
            if not hasattr(ctx.store.db, "read_snapshot"):
                raise RuntimeError("Cloned SQLite snapshot capability is missing")
            with ctx.store.db.read_snapshot():
                if ctx.store.db.query("SELECT 1 AS checked") != [{"checked": 1}]:
                    raise RuntimeError("Cloned SQLite snapshot did not read back")
        finally:
            # The ASGI lifespan was never started. Only close resources created by the clone factory.
            ctx.market_data.close()
            if ctx.market_watch is not None:
                ctx.market_watch.close()
            ctx.store.db.close()
    return {"port": profile["port"], "clone_validated": True, "original": original,
            "learning_receipt": receipt, "sqlite_snapshot": True}


def powershell(source):
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", source],
                          check=True, capture_output=True, text=True, timeout=20).stdout.strip()


def listener(port):
    output = powershell(
        f"$s=Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue;"
        " if ($s) { $s | Select-Object -First 1 -ExpandProperty OwningProcess }")
    return int(output) if output else None


def assert_original_listener(profile):
    pid = listener(profile["port"])
    if pid != profile["observed_pid"]:
        raise RuntimeError("Active listener PID differs from the verified capture")
    args = " ".join(profile["arguments"])
    known = powershell(
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
        f" if ($p.Name -eq 'python.exe' -and $p.CommandLine.EndsWith('{args}')) {{ 'verified' }}")
    if known != "verified":
        raise RuntimeError("Active listener command differs from the verified profile")
    return pid


def flat_check(profile):
    for attempt in range(4):
        try:
            return current(profile, require_closed=True)
        except (OSError, RuntimeError):
            if attempt == 3:
                raise
            sleep(2)


def online(port):
    with socket.socket() as connection:
        connection.settimeout(.5)
        return connection.connect_ex(("127.0.0.1", port)) == 0


def start(profile):
    if online(profile["port"]):
        raise RuntimeError("Paper API port is already in use. No duplicate worker started")
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
    name = ARTIFACTS / f"worker-{profile['port']}-{stamp}"
    with name.with_suffix(".stdout").open("ab") as out, name.with_suffix(".stderr").open("ab") as err:
        return subprocess.Popen(
            [profile["python_launcher"], *profile["arguments"]], cwd=ROOT,
            env=launch_environment(profile), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        )


def wait_until_healthy(profile, before, *, rollout=None):
    deadline = monotonic() + 120
    last_error = None
    while monotonic() < deadline:
        try:
            after = current(profile, require_closed=True)
            runtime = after["runtime_checks"] or {}
            if (runtime.get("sqlite_file_read_snapshots") is not True or not runtime.get("audit_learning_receipt")
                    or runtime["audit_learning_receipt"] != audit_learning_receipt(datetime.now(IST))):
                raise RuntimeError("The live worker did not report the expected SQLite and learning runtime checks")
            outcomes = request(profile, "/paper/outcomes?limit=1000")
            if len(outcomes["outcomes"]) != min(before["history"]["paper_outcomes"]["count"], 1000):
                raise RuntimeError("Paper outcome API history count changed")
            dashboard = HTTPConnection("127.0.0.1", profile["dashboard_port"], timeout=3)
            try:
                dashboard.request("GET", "/_stcore/health")
                if dashboard.getresponse().status != 200:
                    raise RuntimeError("Dashboard health endpoint rejected the check")
            finally:
                dashboard.close()
            if any(after[key] != before[key] for key in ("identity", "history", "cash", "equity")):
                raise RuntimeError("Persisted paper account history or balance changed during restart")
            if rollout == "entry-limits":
                if profile["port"] == 8004:
                    counter = after["daily_trade_counter"] or {}
                    if counter.get("mode") != "DISTINCT_OPENING_ORDERS" or counter.get("limit") != 10:
                        raise RuntimeError("Evaluation worker is missing the opening-order quota")
                elif (100000 - after["equity"] >= 2000 and not str(after["entry_pause_reason"]).endswith(
                        "PAPER_CUMULATIVE_LOSS_LIMIT_REACHED")):
                    raise RuntimeError("Original worker did not expose its research-only loss guard")
            return after
        except (OSError, RuntimeError) as exc:
            last_error = str(exc)
            sleep(2)
    raise RuntimeError(f"Paper worker post-start verification timed out: {last_error}")


def restart_after_close(profiles, session, *, rollout=None):
    now = datetime.now(IST)
    if now.date().isoformat() != session or not time(15, 40) <= now.time() < time(20):
        raise RuntimeError("Restart is restricted to the specified after-close session")
    baseline_report = ARTIFACTS / f"worker-restart-{session}.json"
    report_path = baseline_report
    if rollout:
        if json.loads(baseline_report.read_text(encoding="utf-8")).get("status") != "COMPLETE":
            raise RuntimeError("The baseline restart has not completed")
        proof = ARTIFACTS / f"entry-limits-regression-{session}.exit"
        if proof.read_text(encoding="utf-8-sig").strip() != "0":
            raise RuntimeError("Entry-limit regression did not pass")
        report_path = ARTIFACTS / f"worker-restart-{session}-{rollout}.json"
    if report_path.exists():
        raise RuntimeError("A restart report already exists for this session")
    close_report = ARTIFACTS / f"eod-{session}.json"
    if not close_report.is_file():
        raise RuntimeError("The end-of-day audit is unavailable")
    regression = json.loads((ARTIFACTS / f"after-close-validation-{session}.json").read_text(encoding="utf-8-sig"))
    if regression.get("end_to_end_exit_code") != 0:
        raise RuntimeError("The scheduled end-to-end regression did not pass")
    manifest = json.loads((ARTIFACTS / f"worker-profiles-preflight-{session}.json").read_text(encoding="utf-8"))
    preflight = {}
    for profile in profiles:
        port = profile["port"]
        path = ROOT / "config" / f"india-paper-worker-{port}.json"
        if manifest["profiles"][str(port)]["sha256"] != sha256(path.read_bytes()).hexdigest():
            raise RuntimeError(f"Port {port} profile changed since offline verification")
        pid = assert_original_listener(profile)
        validated = validate_clone(profile)
        observed = flat_check(profile)
        preflight[profile["port"]] = {"pid": pid, "clone": validated, "before": observed}
    report = {"session": session, "status": "PREFLIGHT_PASSED", "workers": preflight}

    def write():
        draft = report_path.with_suffix(".tmp")
        draft.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        draft.replace(report_path)

    write()
    try:
        for profile in profiles:
            port = profile["port"]
            before = flat_check(profile)
            pid = assert_original_listener(profile)
            # These existing detached launchers have no console or service stop hook.
            # Stop only the exact verified process after the closed-session flat-ledger checks.
            powershell(f"Stop-Process -Id {pid} -ErrorAction Stop")
            deadline = monotonic() + 20
            while online(port) and monotonic() < deadline:
                sleep(.2)
            if online(port):
                raise RuntimeError(f"Original listener did not exit on port {port}")
            child = start(profile)
            report["workers"][port]["replacement_launcher_pid"] = child.pid
            report["workers"][port]["after"] = wait_until_healthy(profile, before, rollout=rollout)
            current_pid = listener(port)
            if current_pid is None or current_pid == pid:
                raise RuntimeError("Replacement listener PID could not be verified")
            report["workers"][port]["replacement_listener_pid"] = current_pid
            profile["observed_pid"] = current_pid
            profile_path = ROOT / "config" / f"india-paper-worker-{port}.json"
            profile_draft = profile_path.with_suffix(".tmp")
            profile_draft.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
            profile_draft.replace(profile_path)
            write()
        report["status"] = "COMPLETE"
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        report.update(status="STOPPED_ON_ERROR", reason=str(exc))
        raise
    finally:
        write()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "start", "restart-after-close"))
    parser.add_argument("--port", type=int, choices=WORKERS)
    parser.add_argument("--session")
    parser.add_argument("--rollout", choices=("entry-limits",))
    args = parser.parse_args()
    if args.mode == "start" and not args.port:
        parser.error("Start requires one explicit port")
    profiles = [read_profile(port) for port in (args.port,) if port] if args.port else [
        read_profile(port) for port in WORKERS]
    if args.mode == "validate":
        result = [validate_clone(profile) for profile in profiles]
        if args.session:
            now = datetime.now(IST)
            if args.session != now.date().isoformat():
                parser.error("A scheduled validation manifest requires today's IST date")
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            manifest = {
                "session": args.session, "verified_at": now.isoformat(),
                "profiles": {
                    str(profile["port"]): {
                        "sha256": sha256((ROOT / "config" / f"india-paper-worker-{profile['port']}.json").read_bytes()).hexdigest(),
                        "listener_pid": assert_original_listener(profile), "verification": verification,
                    }
                    for profile, verification in zip(profiles, result)
                },
            }
            path = ARTIFACTS / f"worker-profiles-preflight-{args.session}.json"
            draft = path.with_suffix(".tmp")
            draft.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            draft.replace(path)
        print(json.dumps(result, indent=2))
    elif args.mode == "start":
        profile = profiles[0]
        validate_clone(profile)
        before = ledger_state(profile)
        if before["positions"] or before["reservations"] or before["persisted_open_orders"]:
            raise RuntimeError("Cold startup requires a flat ledger in this launcher")
        print(json.dumps({"port": profile["port"], "launcher_pid": start(profile).pid}))
    else:
        if not args.session:
            parser.error("Scheduled restart requires a session date")
        print(json.dumps(restart_after_close(profiles, args.session, rollout=args.rollout), indent=2))


if __name__ == "__main__":
    main()

