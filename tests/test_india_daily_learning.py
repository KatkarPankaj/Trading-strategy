from datetime import date, datetime, time
import json
import sqlite3
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import india_daily_learning as daily
from scripts.actual_market_paper_close import scheduled_close
from stockmarket.dashboard.india_assistant import daily_learning_status

DAY = date(2026, 12, 29)
NOW = datetime.combine(DAY, time(16, 10), daily.IST)


def sample():
    return pd.DataFrame([[100., 101., 99., 100., 50.]]*75, columns=daily.annual.OHLCV,
                        index=pd.date_range(datetime.combine(DAY, daily.START, daily.IST), periods=75, freq="5min"))


def test_session_cutoff_duplicate_and_gap():
    assert list(daily.sessions(DAY, NOW.replace(hour=15,minute=30))) == []
    assert list(daily.sessions(DAY.replace(day=25), NOW)) == [DAY.replace(day=28), DAY]
    frame = sample()
    assert len(daily.validated(pd.concat([frame,frame]), DAY)) == 75
    with pytest.raises(ValueError):
        daily.validated(frame.iloc[:-1], DAY)
    with pytest.raises(ValueError):
        daily.validated(pd.concat([frame,frame*2]), DAY)


def test_only_missing_symbols_requested(tmp_path, monkeypatch):
    monkeypatch.setattr(daily,"BASE",tmp_path)
    monkeypatch.setattr(daily,"STATE",tmp_path/"status.json")
    monkeypatch.setattr(daily,"sleep",lambda _:None)
    monkeypatch.setattr(daily.annual,"BENCHMARKS",{})
    provider=Mock()
    provider.get_ohlcv.return_value=sample()
    daily.load_new([DAY], {"TEST": object()},provider,{})
    assert provider.get_ohlcv.call_count==2
    daily.load_new([DAY], {"TEST": object()},provider,{})
    assert provider.get_ohlcv.call_count==2
    (tmp_path/str(DAY)/"TEST.csv").unlink()
    daily.load_new([DAY], {"TEST": object()},provider,{})
    assert provider.get_ohlcv.call_count==3


def test_retry_and_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setattr(daily,"STATE",tmp_path/"status.json")
    monkeypatch.setattr(daily,"sleep",lambda _:None)
    cfg=daily.settings()
    state={"stage":"close"}
    action=Mock(side_effect=[sqlite3.OperationalError("interrupted"),None])
    daily.retry(state,cfg,action)
    assert state["attempt"]==2 and state["status"]=="COMPLETE"
    broken=Mock(side_effect=ValueError("incomplete"))
    with pytest.raises(ValueError):
        daily.retry(state,cfg,broken)
    assert broken.call_count==cfg["attempts_per_run"] and state["status"]=="FAILED"


def test_report_snapshot_is_read_only_and_bounded(tmp_path, monkeypatch):
    path=tmp_path/"paper.db"
    sqlite3.connect(path).close()
    with pytest.raises(ValueError):
        daily.CloseReader(path, 999)
    with daily.closing(daily.CloseReader(path, 20)) as reader:
        with pytest.raises(sqlite3.OperationalError):
            reader.query("CREATE TABLE invalid(id)")
        monkeypatch.setattr(daily,"monotonic",Mock(side_effect=[0,21]))
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            reader.query("WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM seq WHERE x<5000) "
                         "SELECT SUM(x) FROM seq")
        assert not reader.conn.in_transaction


def test_close_request_is_idempotent_and_recovers(tmp_path):
    def run():
        return scheduled_close(None,tmp_path/"paper.db",None,None,daily.annual.SESSION,
                               NOW.replace(hour=15,minute=30),budget=31666.66)
    assert run()==run()
    assert len(list((tmp_path/"close-requests").glob("*.json")))==1
    saved=dict(scope=daily.annual.SCOPE,session=str(DAY),local_learning={"observations":1})
    daily.write_report(tmp_path/"closing-evidence"/f"{DAY}-actual-close-v1-sample.json",saved)
    assert run()==saved


def test_dashboard_reports_retry_and_next_window(tmp_path):
    folder=tmp_path/"IN"/"daily-learning"
    folder.mkdir(parents=True)
    (folder/"status.json").write_text(json.dumps({"status":"FAILED","failure":"timeout"}))
    state, latest, next_time=daily_learning_status(NOW,tmp_path)
    assert state["failure"]=="timeout" and not latest
    assert next_time==NOW.replace(hour=17,minute=10)
