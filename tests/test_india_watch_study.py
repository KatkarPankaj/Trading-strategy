from datetime import timedelta
import json

import numpy as np
import pandas as pd

from scripts.india_watch_study import SESSION, metrics, triggers, simulate, _instruments
from stockmarket.core.ai.relative_plan import watch_condition
from stockmarket.core.ai.historical_learning import watch_study
from stockmarket.dashboard.india_assistant import question_context


def test_watch_reasons_and_partial_bar():
    times = pd.date_range("2026-12-29 09:15", periods=22, freq="5min", tz=SESSION.zone)
    frame = pd.DataFrame(100., index=times, columns=["high", "low", "close", "volume"])
    plan = dict(condition="BREAKOUT", expires_at=(times[-1]+timedelta(hours=1)).isoformat())
    def reason(data, n=4):
        return watch_condition(plan, data, SESSION, times[n])
    assert reason(frame) == "AI_WATCH_INDICATOR_WARMUP"
    assert reason(frame.drop(times[1])) == "AI_WATCH_MISSING_CANDLES"
    assert reason(frame.iloc[:3]) == "AI_WATCH_STALE_CANDLES"
    assert reason(frame, 21) == "AI_WATCH_VOLUME_UNCONFIRMED"
    frame.loc[times[4], "volume"] = 0
    assert reason(frame) == "AI_WATCH_INDICATOR_WARMUP"
    assert reason(frame, 5) == "AI_WATCH_INVALID_CANDLES"


def test_seasonal_volume_does_not_shorten_breakout_or_use_future_bars():
    bars = np.array([[100, 101, 99, 100, 100]]*25, dtype=float)
    bars[3] = [100, 103, 99, 102, 125]
    baseline = np.full(25, 100.)
    assert [(i,w) for i,w,c,_ in triggers(bars, baseline, 5) if c=="breakout"] == [(4,1),(4,3)]
    baseline[3] = 110
    assert not list(triggers(bars, baseline, 5))


def test_same_bar_ambiguity_and_holding_period():
    inst = _instruments()["SUNPHARMA"]
    bars = np.array([[2000, 2001, 1999, 2000, 100]]*35, dtype=float)
    bars[28, 1] = 2300
    assert simulate(inst, bars, 4, 2, 34, "reference", "fixed")[-2:] == (False, "time")
    bars[6, 1:3] = [2300, 1900]
    outcome = simulate(inst, bars, 4, 2, 34, "reference", "fixed")
    assert outcome[-2:] == (True, "stop")
    assert metrics([(1, *outcome)], 1)["passed"] == 0
    json.dumps(metrics([], 1), allow_nan=False)
    json.dumps(metrics([(1, *outcome)], 1), allow_nan=False)
    assert question_context("WATCH warm-up for CIPLA", {"CIPLA": 1}, {}) == ("study", "CIPLA")


def test_local_study_round_trip(tmp_path, monkeypatch):
    from stockmarket.dashboard import india_assistant
    directory = tmp_path / "IN"
    directory.mkdir()
    row = dict(fold="test", execution="reference", candles=21, stop="fixed", cohort="all",
               n=5, passed=0, target_first_pct=20)
    report = dict(status="SHADOW_ONLY", market="IN", external_ai_permitted=False,
                  start="2025-12-23", end="2026-12-22", test_start="2026-10-23",
                  summary=[row], details=[dict(row, by="symbol", value="CIPLA")], coverage={})
    path = directory / "watch-study.json"
    path.write_text(json.dumps(report))
    monkeypatch.setattr(india_assistant, "watch_study", lambda: watch_study(root=tmp_path))
    message, tables = india_assistant.study_answer("WATCH warm-up for CIPLA", "CIPLA")
    assert "0 of 5" in message and tables["test by symbol"] == report["details"]
    path.write_text("{}")
    assert not watch_study(root=tmp_path)
