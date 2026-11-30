from __future__ import annotations

import pytest

from stockmarket.core.india_live import (
    IndiaExecutionMode, IndiaExecutionSettings, IndiaLiveBlocked,
    IndiaPilotLimits, pending_approval_identity,
)


def test_default_is_paper_and_every_live_switch_is_off():
    settings = IndiaExecutionSettings.from_env({})
    assert settings.mode is IndiaExecutionMode.PAPER
    assert settings.live_trading_enabled is False
    assert settings.live_auto_enabled is False
    assert settings.entries_paused is True
    assert settings.max_holding_minutes == 0
    assert settings.eod_exit_minutes == 0
    limits = settings.pilot_limits
    assert limits.capital_allocation_inr == 20_000
    assert limits.max_position_value_inr == 5_000
    assert limits.max_concurrent_positions == 3
    assert limits.max_trades_per_day == 10
    assert limits.daily_loss_limit_inr == 500
    assert limits.max_simultaneous_exposure_inr == 15_000
    assert limits.minimum_capital_reserve_inr == 5_000
    assert limits.cumulative_loss_limit_inr == 500


def test_max_holding_and_eod_exit_windows_are_configurable_and_validated():
    settings = IndiaExecutionSettings.from_env({
        "INDIA_LIVE_MAX_HOLD_MINUTES": "90",
        "INDIA_LIVE_EOD_EXIT_MINUTES": "15",
    })
    assert settings.max_holding_minutes == 90
    assert settings.eod_exit_minutes == 15
    with pytest.raises(ValueError, match="INDIA_LIVE_MAX_HOLD_MINUTES"):
        IndiaExecutionSettings.from_env({"INDIA_LIVE_MAX_HOLD_MINUTES": "-1"})
    assert settings.paper_database != settings.live_database


def test_modes_are_independent_and_auto_requires_all_opt_ins():
    manual = IndiaExecutionSettings.from_env({"INDIA_EXECUTION_MODE": "LIVE_MANUAL"})
    assert "LIVE_TRADING_ENABLED is false" in manual.readiness_blockers()
    auto = IndiaExecutionSettings.from_env({
        "INDIA_EXECUTION_MODE": "LIVE_AUTO", "LIVE_TRADING_ENABLED": "true",
        "LIVE_AUTO_ENABLED": "true", "INDIA_LIVE_ENTRIES_PAUSED": "false",
    })
    assert "static IP/API source has not been verified with Zerodha" in auto.readiness_blockers()
    assert "broker/exchange algorithm approval is unconfirmed" in auto.readiness_blockers()


def test_paper_or_unapproved_manual_entry_is_blocked():
    settings = IndiaExecutionSettings()
    with pytest.raises(IndiaLiveBlocked, match="PAPER"):
        settings.require_live_entry(user_approved=True, reconciliation_ok=True,
                                    market_open=True, instrument_verified=True)
    manual = IndiaExecutionSettings(mode=IndiaExecutionMode.LIVE_MANUAL,
                                    live_trading_enabled=True, entries_paused=False)
    with pytest.raises(IndiaLiveBlocked, match="explicit dashboard approval"):
        manual.require_live_entry(user_approved=False, reconciliation_ok=True,
                                  market_open=True, instrument_verified=True)


@pytest.mark.parametrize("kwargs, phrase", [
    ({"paper": True}, "paper/simulated"),
    ({"external_ai": True}, "external AI"),
    ({"retain_raw_data": True}, "retain Kite"),
])
def test_restricted_kite_data_use_fails_closed(kwargs, phrase):
    with pytest.raises(IndiaLiveBlocked, match=phrase):
        IndiaExecutionSettings().require_market_data_use(**kwargs)


def test_pilot_limits_cover_capital_positions_trade_count_and_loss():
    limits = IndiaPilotLimits()
    limits.validate_entry(value_inr=5_000, available_funds_inr=10_000,
                         open_positions=0, trades_today=9,
                         daily_realized_loss_inr=499, cumulative_pilot_loss_inr=499)
    with pytest.raises(IndiaLiveBlocked, match="INR 5,000"):
        limits.validate_entry(value_inr=5_001, available_funds_inr=20_000,
                              open_positions=0, trades_today=0,
                              daily_realized_loss_inr=0, cumulative_pilot_loss_inr=0)
    with pytest.raises(IndiaLiveBlocked, match="daily loss limit"):
        limits.validate_entry(value_inr=1_000, available_funds_inr=10_000,
                              open_positions=0, trades_today=0,
                              daily_realized_loss_inr=500, cumulative_pilot_loss_inr=0)


def test_pilot_limits_are_configurable_and_cumulative_capital_is_enforced():
    settings = IndiaExecutionSettings.from_env({
        "INDIA_PILOT_CAPITAL_ALLOCATION_INR": "12000",
        "INDIA_PILOT_MAX_POSITION_VALUE_INR": "2500",
        "INDIA_PILOT_MAX_CONCURRENT_POSITIONS": "2",
        "INDIA_PILOT_MAX_TRADES_PER_DAY": "4",
        "INDIA_PILOT_DAILY_LOSS_LIMIT_INR": "125",
        "INDIA_PILOT_MAX_SIMULTANEOUS_EXPOSURE_INR": "9000",
        "INDIA_PILOT_MIN_CAPITAL_RESERVE_INR": "3000",
        "INDIA_PILOT_CUMULATIVE_LOSS_LIMIT_INR": "600",
    })
    assert settings.pilot_limits.capital_allocation_inr == 12_000
    assert settings.pilot_limits.max_concurrent_positions == 2
    settings.pilot_limits.validate_entry(
        value_inr=2_000, available_funds_inr=10_000,
        open_positions=0, trades_today=0,
        daily_realized_loss_inr=0, cumulative_pilot_loss_inr=0,
        currently_allocated_capital_inr=6_500,
    )
    with pytest.raises(IndiaLiveBlocked, match="maximum simultaneous capital exposure"):
        settings.pilot_limits.validate_entry(
            value_inr=2_000, available_funds_inr=10_000,
            open_positions=0, trades_today=0,
            daily_realized_loss_inr=0, cumulative_pilot_loss_inr=0,
            currently_allocated_capital_inr=8_000,
        )


def test_pilot_rejects_noninteger_position_count_and_nonfinite_risk_inputs():
    with pytest.raises(ValueError, match="integers"):
        IndiaPilotLimits(max_concurrent_positions=1.5)
    with pytest.raises(IndiaLiveBlocked, match="finite numeric"):
        IndiaPilotLimits().validate_entry(
            value_inr=float("nan"), available_funds_inr=1000,
            open_positions=0, trades_today=0,
            daily_realized_loss_inr=0, cumulative_pilot_loss_inr=0,
        )


def test_pilot_boundaries_reserve_and_all_loss_components_are_inclusive():
    limits = IndiaPilotLimits()
    limits.validate_entry(value_inr=5_000, available_funds_inr=10_000,
        open_positions=2, trades_today=9, daily_realized_loss_inr=200,
        daily_unrealized_loss_inr=200, daily_charges_inr=99,
        cumulative_pilot_loss_inr=0, currently_allocated_capital_inr=10_000,
        pending_entry_exposure_inr=0)
    with pytest.raises(IndiaLiveBlocked, match="funds/reserve"):
        limits.validate_entry(value_inr=1_000, available_funds_inr=5_999,
            open_positions=0, trades_today=0, daily_realized_loss_inr=0,
            cumulative_pilot_loss_inr=0)
    with pytest.raises(IndiaLiveBlocked, match="maximum simultaneous capital exposure"):
        limits.validate_entry(value_inr=1, available_funds_inr=6_000,
            open_positions=0, trades_today=0, daily_realized_loss_inr=0,
            cumulative_pilot_loss_inr=0, currently_allocated_capital_inr=10_000,
            pending_entry_exposure_inr=5_000)
    with pytest.raises(IndiaLiveBlocked, match="concurrent position"):
        limits.validate_entry(value_inr=1, available_funds_inr=6_000,
            open_positions=3, trades_today=0, daily_realized_loss_inr=0,
            cumulative_pilot_loss_inr=0)
    with pytest.raises(IndiaLiveBlocked, match="daily trade limit"):
        limits.validate_entry(value_inr=1, available_funds_inr=6_000,
            open_positions=0, trades_today=10, daily_realized_loss_inr=0,
            cumulative_pilot_loss_inr=0)
    with pytest.raises(IndiaLiveBlocked, match="daily loss limit"):
        limits.validate_entry(value_inr=1, available_funds_inr=6_000,
            open_positions=0, trades_today=0, daily_realized_loss_inr=300,
            daily_unrealized_loss_inr=150, daily_charges_inr=50,
            cumulative_pilot_loss_inr=0)


def test_new_exposure_and_reserve_settings_must_fit_inside_allocation():
    with pytest.raises(ValueError, match="exposure plus minimum reserve"):
        IndiaPilotLimits(capital_allocation_inr=20_000,
            max_simultaneous_exposure_inr=16_000, minimum_capital_reserve_inr=5_000)


def test_live_database_must_be_separate_and_approval_key_is_stable():
    with pytest.raises(ValueError, match="separately"):
        IndiaExecutionSettings.from_env({"INDIA_PAPER_DATABASE_URL": "same",
                                         "INDIA_LIVE_DATABASE_URL": "same"})
    key = pending_approval_identity("proposal-7", "strategy-v2")
    assert key == pending_approval_identity("proposal-7", "strategy-v2")
    assert key != pending_approval_identity("proposal-8", "strategy-v2")
    with pytest.raises(ValueError, match="separately"):
        IndiaExecutionSettings.from_env({
            "INDIA_EXECUTION_MODE": "LIVE_MANUAL",
            "DATABASE_URL": "sqlite:///outputs/paper_india.db",
            "INDIA_LIVE_DATABASE_URL": "outputs/paper_india.db",
        })
