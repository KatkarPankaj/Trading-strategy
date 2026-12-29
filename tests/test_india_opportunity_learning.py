from datetime import date

import numpy as np
import pandas as pd

from scripts import india_opportunity_learning as study
from scripts import india_opportunity_observer as observer
from stockmarket.dashboard.india_assistant import question_context


def candles():
    bars = np.array([[1000,1002,998,1000,100]] * 75, dtype=float)
    bars[5] = [1000,1005,999,1004,200]
    return bars


def test_future_mutation_preserves_levels_and_index_regime():
    bars = candles()
    first = list(study.proposals(bars, bars, .1))
    bars[6:] *= 2
    after = list(study.proposals(bars, bars, .1))
    assert first and [r for r in first if r["i"]==6] == [r for r in after if r["i"]==6]
    assert first[0]["target"] == 1006
    assert first[0]["stop"] == 997.9


def test_path_is_capped_and_ambiguous_stop_wins():
    bars = candles()
    plan = dict(i=6, stop=990., target=1020.)
    inst = study._instruments()["SUNPHARMA"]
    bars[30,1] = 1050
    result = study.evaluate(inst, plan, bars, "reference")
    assert result["outcome"] == "time" and not result["touched"]
    bars[8,1:3] = [1022,980]
    result = study.evaluate(inst, plan, bars, "reference")
    assert result["outcome"] == "stop" and result["target_minutes"] is None
    assert result["mfe_pct"] > 0 and result["mae_pct"] > 0
    bars[8,2] = 998
    assert study.evaluate(inst, plan, bars, "reference")["target_minutes"] == 15
    bars[8,1] = np.nan
    assert study.evaluate(inst, plan, bars, "reference")["status"] == "unresolved"


def test_close_observer_without_network(monkeypatch):
    day = date(2026,12,29)
    frame = pd.DataFrame(candles(), columns=study.FIELDS, index=pd.date_range(
        "2026-12-29 09:15", periods=75, freq="5min", tz=study.IST))
    class Provider:
        def __init__(self, *args, **kwargs):
            pass

        def get_ohlcv(self, *args):
            return frame

        def close(self):
            pass
    monkeypatch.setattr(observer, "UpstoxProvider", Provider)
    monkeypatch.setattr(observer.Path, "read_text", lambda self, **kw: "unused")
    monkeypatch.setattr(observer, "_instruments", lambda: {"SUNPHARMA": inst})
    monkeypatch.setattr(observer, "sleep", lambda _: None)
    from types import SimpleNamespace
    inst = SimpleNamespace(tick_size=.1)
    monkeypatch.setattr(observer, "episodes", lambda *args: [])
    frozen = dict(version="test", symbols=["SUNPHARMA"], frozen_at="2026-12-29T12:00:00+05:30")
    paper = dict(risks=[dict(symbol="SUNPHARMA", entry=1000, side="BUY", target=1004, stop=990,
                             at="2026-12-29T09:41:00+05:30")])
    result = observer.collect(day, frozen, paper)
    assert result["fold"] == "retrospective" and result["complete"]
    assert paper["risks"][0]["review"] == "neither"
    assert all(not row["eligible"] for row in observer.rank([]))


def test_assistant_discovery_questions():
    for q in ("Which setups have positive historical expectancy?", "Why is this opportunity worth considering?",
              "What stocks should I watch tomorrow?", "What evidence supports the recommendation?",
              "What is the estimated probability of reaching the target?", "Validate today's paper trades"):
        assert question_context(q, {}, {}) == ("discovery", None)
