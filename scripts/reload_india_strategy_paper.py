"""Reload the strategy-led Upstox worker only after a verified normal close."""

import argparse
from contextlib import closing
from datetime import datetime, time
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import sleep
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from scripts.india_paper_worker_profiles import listener, powershell
from scripts.run_india_upstox_paper import ROOT, environment


PORT = 8006
FOLDER = ROOT / "outputs/india-upstox-paper"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-pid", type=int, required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    if now.date().isoformat() != args.session or now.time() < time(15, 30):
        raise RuntimeError("The specified India session must be closed")
    env = environment()
    token = (ROOT / Path(env["API_TOKEN_FILE"])).read_text(encoding="utf-8-sig").strip()

    def request(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = Request(f"http://127.0.0.1:{PORT}{path}", data=data,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    def verify_flat():
        health, loop = request("/health"), request("/paper/loop")
        monitor = loop.get("protective_monitor") or {}
        if (health.get("trading_mode") != "PAPER" or health.get("upstox_market_data") is not True
                or health.get("paper_decision_mode") == "AI_LED"
                or loop.get("operator_entries_enabled") is not False
                or not monitor.get("recovery_complete") or monitor.get("state") != "HEALTHY"):
            raise RuntimeError("The paused strategy-led worker must be healthy and reconciled")
        with closing(sqlite3.connect((FOLDER / "paper.db").as_uri() + "?mode=ro", uri=True)) as db:
            stamp = db.execute("SELECT payload FROM audit_log WHERE action='PAPER_WORKER_BOUND'").fetchone()
            if not stamp or json.loads(stamp[0]).get("data_scope") != "IN_REAL_MARKET_UPSTOX":
                raise RuntimeError("Unexpected ledger")
            checks = (
                "SELECT 1 FROM positions WHERE quantity<>0 LIMIT 1",
                "SELECT 1 FROM execution_reservations LIMIT 1",
                "SELECT 1 FROM autonomous_paper_cycle_locks LIMIT 1",
                "SELECT 1 FROM autonomous_research_runs WHERE status='RUNNING' LIMIT 1",
                "SELECT 1 FROM orders WHERE status NOT IN ('FILLED','CANCELLED','REJECTED','EXPIRED','FAILED') LIMIT 1",
            )
            if any(db.execute(query).fetchone() for query in checks):
                raise RuntimeError("The paper ledger has unresolved activity")
        if request("/orders?open_only=true") or not request("/recovery/reconcile", {}).get("clean"):
            raise RuntimeError("Open orders or a reconciliation discrepancy remain")

    if listener(PORT) != args.expected_pid:
        raise RuntimeError("The strategy-led listener changed")
    verify_flat()
    subprocess.run([sys.executable, "-m", "scripts.run_india_upstox_paper", "check"], cwd=ROOT, check=True)
    verify_flat()
    if listener(PORT) != args.expected_pid:
        raise RuntimeError("The strategy-led listener changed during verification")
    powershell(f"Stop-Process -Id {args.expected_pid} -ErrorAction Stop")
    for _ in range(20):
        if listener(PORT) is None:
            break
        sleep(.25)
    else:
        raise RuntimeError("The previous listener did not release the port")
    with (FOLDER / "economics-reload.stdout.log").open("ab") as out, (
            FOLDER / "economics-reload.stderr.log").open("ab") as err:
        child = subprocess.Popen([sys.executable, "-m", "scripts.run_india_upstox_paper", "api"],
                                 cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    for _ in range(45):
        if child.poll() is not None:
            raise RuntimeError("The reloaded strategy-led worker exited")
        try:
            verify_flat()
        except (OSError, RuntimeError):
            sleep(1)
        else:
            if request("/kill-switch").get("active"):
                raise RuntimeError("A persisted kill switch still requires operator review")
            result = request("/paper/loop/control", {"entries_enabled": True, "operator": "local-operator",
                "reason": "Verified flat-book reload of the stressed reward-to-risk gate"})
            if result.get("operator_entries_enabled") is not True:
                raise RuntimeError("Could not verify paper entry control")
            print("Reloaded the reconciled strategy-led account and restored its paper entry toggle")
            return
    raise RuntimeError("The reloaded worker did not pass verification")


if __name__ == "__main__":
    main()
