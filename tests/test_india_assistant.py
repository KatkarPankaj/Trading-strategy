from datetime import datetime, timezone

from streamlit.testing.v1 import AppTest

from stockmarket.dashboard.india_assistant import _ranked, question_context


def test_symbols_and_natural_language_followups():
    symbols = {"CIPLA": "XNSE:CIPLA", "M&M": "XNSE:M&M"}
    assert question_context("Why was Cipla rejected?", symbols, {}) == ("symbol", "CIPLA")
    assert question_context("What was its stop?", symbols, {"symbol": "CIPLA"}) == ("symbol", "CIPLA")
    assert question_context("Top 10 for tomorrow", symbols, {}) == ("watch", None)
    assert question_context("Which strategy is performing best?", symbols, {}) == ("performance", None)


def test_next_session_watchlist_does_not_treat_expired_research_as_active():
    now = datetime(2026, 12, 23, 11, tzinfo=timezone.utc)
    shortlist = {"evaluated_at": "2026-12-23T08:00:00+00:00", "candidates": [
        {"instrument_id": "XNSE:CIPLA", "decision": "WATCH", "rank": 1,
         "expires_at": "2026-12-23T09:00:00+00:00"},
    ]}
    ranked, active = _ranked([("id", shortlist)], now, now.date().replace(day=24))
    assert ranked[0][1]["instrument_id"] == "XNSE:CIPLA"
    assert not active
    shortlist["evaluated_at"] = "2026-12-24T08:00:00+00:00"
    assert _ranked([("id", shortlist)], now, now.date().replace(day=24)) == ([], False)


def test_chat_retains_messages_without_calling_external_ai(monkeypatch):
    from stockmarket.dashboard import india_assistant

    monkeypatch.setenv("INDIA_ASSISTANT_OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setenv("INDIA_ASSISTANT_OPENAI_MODEL", "fake-test-model")
    calls = []

    def external(question, key, model):
        calls.append(question)
        return "General explanation."

    monkeypatch.setattr(india_assistant, "external_explanation", external)
    app = AppTest.from_string("""
from stockmarket.dashboard.india_assistant import trading_assistant
class Client:
    def get(self, path, **kwargs):
        if path == "/paper/loop":
            return {"market": "IN", "trading_mode": "PAPER"}
        return {}
trading_assistant(Client(), {})
""").run()
    app.chat_input[0].set_value("Explain VWAP mathematically").run()
    assert not app.exception and len(app.chat_message) == 2
    assert not calls
    next(button for button in app.button if button.label == "Approve one external AI call").click().run()
    assert not app.exception and len(app.chat_message) == 3
    assert calls == ["Explain VWAP mathematically"]
    app.run()
    assert len(calls) == 1
