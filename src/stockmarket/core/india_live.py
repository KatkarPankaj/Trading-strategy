"""Fail-closed controls for a future Zerodha India execution path.

This module deliberately does not place broker requests. It defines mode, consent and
pilot-risk boundaries used by the adapter/API layer before any live capability is wired.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from math import isfinite
from pathlib import Path
from typing import Mapping


class IndiaExecutionMode(str, Enum):
    PAPER = "PAPER"
    LIVE_MANUAL = "LIVE_MANUAL"
    LIVE_AUTO = "LIVE_AUTO"


class IndiaLiveBlocked(RuntimeError):
    pass


def _flag(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    value = env.get(name, str(default).lower()).strip().lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


@dataclass(frozen=True, slots=True)
class IndiaExecutionSettings:
    mode: IndiaExecutionMode = IndiaExecutionMode.PAPER
    live_trading_enabled: bool = False
    live_auto_enabled: bool = False
    entries_paused: bool = True
    kite_paper_market_data_permitted: bool = False
    external_ai_data_permission_confirmed: bool = False
    data_retention_permission_confirmed: bool = False
    static_ip_verified: bool = False
    broker_algo_approval_confirmed: bool = False
    paper_database: str = "outputs/paper_india.db"
    live_database: str = "outputs/live_india.db"
    max_holding_minutes: int = 0
    eod_exit_minutes: int = 0
    stop_reprice_max_bps: int = 0
    target_timeout_seconds: int = 0
    pilot_limits: "IndiaPilotLimits" = field(default_factory=lambda: IndiaPilotLimits())

    def __post_init__(self) -> None:
        for name in ("max_holding_minutes", "eod_exit_minutes", "stop_reprice_max_bps", "target_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")

        if self.stop_reprice_max_bps > 100:
            raise ValueError("stop_reprice_max_bps cannot exceed 100")
        if self.target_timeout_seconds > 60:
            raise ValueError("target_timeout_seconds cannot exceed 60")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "IndiaExecutionSettings":
        env = os.environ if env is None else env
        raw = env.get("INDIA_EXECUTION_MODE", "PAPER").strip().upper()
        try:
            mode = IndiaExecutionMode(raw)
        except ValueError:
            raise ValueError("INDIA_EXECUTION_MODE must be PAPER, LIVE_MANUAL, or LIVE_AUTO") from None
        paper_db = env.get("INDIA_PAPER_DATABASE_URL") or env.get(
            "DATABASE_URL", "outputs/paper_india.db")
        live_db = env.get("INDIA_LIVE_DATABASE_URL", "outputs/live_india.db")
        if not paper_db.strip() or not live_db.strip() \
                or cls._database_identity(paper_db) == cls._database_identity(live_db):
            raise ValueError("India paper and live databases must be configured separately")
        return cls(
            mode=mode,
            live_trading_enabled=_flag(env, "LIVE_TRADING_ENABLED"),
            live_auto_enabled=_flag(env, "LIVE_AUTO_ENABLED"),
            entries_paused=_flag(env, "INDIA_LIVE_ENTRIES_PAUSED", True),
            kite_paper_market_data_permitted=_flag(env, "KITE_PAPER_MARKET_DATA_PERMITTED"),
            external_ai_data_permission_confirmed=_flag(env, "KITE_EXTERNAL_AI_DATA_PERMISSION_CONFIRMED"),
            data_retention_permission_confirmed=_flag(env, "KITE_DATA_RETENTION_PERMISSION_CONFIRMED"),
            static_ip_verified=_flag(env, "KITE_STATIC_IP_VERIFIED"),
            broker_algo_approval_confirmed=_flag(env, "KITE_ALGO_APPROVAL_CONFIRMED"),
            paper_database=paper_db.strip(), live_database=live_db.strip(),
            max_holding_minutes=cls._nonnegative_minutes(
                env.get("INDIA_LIVE_MAX_HOLD_MINUTES", "0"), "INDIA_LIVE_MAX_HOLD_MINUTES"),
            eod_exit_minutes=cls._nonnegative_minutes(
                env.get("INDIA_LIVE_EOD_EXIT_MINUTES", "0"), "INDIA_LIVE_EOD_EXIT_MINUTES"),
            stop_reprice_max_bps=cls._nonnegative_minutes(
                env.get("INDIA_LIVE_STOP_REPRICE_MAX_BPS", "0"), "INDIA_LIVE_STOP_REPRICE_MAX_BPS"),
            target_timeout_seconds=cls._nonnegative_minutes(
                env.get("INDIA_LIVE_TARGET_TIMEOUT_SECONDS", "0"), "INDIA_LIVE_TARGET_TIMEOUT_SECONDS"),
            pilot_limits=IndiaPilotLimits.from_env(env),
        )

    @staticmethod
    def _nonnegative_minutes(value: object, name: str) -> int:
        try:
            result = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a non-negative integer") from None
        if isinstance(value, bool) or str(result) != str(value).strip() or result < 0:
            raise ValueError(f"{name} must be a non-negative integer")
        return result

    @staticmethod
    def _database_identity(value: str) -> str:
        value = value.strip()
        if value.startswith("sqlite:///"):
            value = value.removeprefix("sqlite:///")
        if "://" not in value:
            return str(Path(value).resolve()).casefold()
        return value.rstrip("/").casefold()

    def readiness_blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        if self.mode is IndiaExecutionMode.PAPER:
            return ()
        if not self.live_trading_enabled:
            blockers.append("LIVE_TRADING_ENABLED is false")
        if self.entries_paused:
            blockers.append("India live entries are paused")
        if not self.static_ip_verified:
            blockers.append("static IP/API source has not been verified with Zerodha")
        if self.paper_database == self.live_database:
            blockers.append("paper and live databases are not isolated")
        if self.mode is IndiaExecutionMode.LIVE_AUTO:
            if not self.live_auto_enabled:
                blockers.append("LIVE_AUTO_ENABLED is false")
            if not self.broker_algo_approval_confirmed:
                blockers.append("broker/exchange algorithm approval is unconfirmed")
        return tuple(blockers)

    def require_live_entry(self, *, user_approved: bool, reconciliation_ok: bool,
                           market_open: bool, instrument_verified: bool) -> None:
        blockers = list(self.readiness_blockers())
        if self.mode is IndiaExecutionMode.PAPER:
            blockers.append("India execution mode is PAPER")
        if self.mode is IndiaExecutionMode.LIVE_MANUAL and not user_approved:
            blockers.append("this entry has no explicit dashboard approval")
        if not reconciliation_ok:
            blockers.append("broker position/order reconciliation failed")
        if not market_open:
            blockers.append("NSE session is not open")
        if not instrument_verified:
            blockers.append("instrument mapping is not verified")
        if blockers:
            raise IndiaLiveBlocked("; ".join(blockers))

    def require_market_data_use(self, *, paper: bool = False, external_ai: bool = False,
                                retain_raw_data: bool = False) -> None:
        if paper and not self.kite_paper_market_data_permitted:
            raise IndiaLiveBlocked("Kite market data is not permitted for paper/simulated trading")
        if external_ai and not self.external_ai_data_permission_confirmed:
            raise IndiaLiveBlocked("permission to transmit Kite data to external AI is unconfirmed")
        if retain_raw_data and not self.data_retention_permission_confirmed:
            raise IndiaLiveBlocked("permission to retain Kite market data is unconfirmed")


@dataclass(frozen=True, slots=True)
class IndiaPilotLimits:
    capital_allocation_inr: float = 20_000
    max_position_value_inr: float = 5_000
    max_concurrent_positions: int = 3
    max_trades_per_day: int = 10
    daily_loss_limit_inr: float = 500
    max_simultaneous_exposure_inr: float = 15_000
    minimum_capital_reserve_inr: float = 5_000
    cumulative_loss_limit_inr: float = 500
    allow_leverage: bool = False
    allow_derivatives: bool = False
    allow_short_selling: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "IndiaPilotLimits":
        """Load operator-adjustable pilot thresholds; unsupported products stay forbidden."""
        defaults = cls()
        try:
            return cls(
                capital_allocation_inr=float(env.get(
                    "INDIA_PILOT_CAPITAL_ALLOCATION_INR", defaults.capital_allocation_inr)),
                max_position_value_inr=float(env.get(
                    "INDIA_PILOT_MAX_POSITION_VALUE_INR", defaults.max_position_value_inr)),
                max_concurrent_positions=int(env.get(
                    "INDIA_PILOT_MAX_CONCURRENT_POSITIONS", defaults.max_concurrent_positions)),
                max_trades_per_day=int(env.get(
                    "INDIA_PILOT_MAX_TRADES_PER_DAY", defaults.max_trades_per_day)),
                daily_loss_limit_inr=float(env.get(
                    "INDIA_PILOT_DAILY_LOSS_LIMIT_INR", defaults.daily_loss_limit_inr)),
                max_simultaneous_exposure_inr=float(env.get(
                    "INDIA_PILOT_MAX_SIMULTANEOUS_EXPOSURE_INR",
                    defaults.max_simultaneous_exposure_inr)),
                minimum_capital_reserve_inr=float(env.get(
                    "INDIA_PILOT_MIN_CAPITAL_RESERVE_INR",
                    defaults.minimum_capital_reserve_inr)),
                cumulative_loss_limit_inr=float(env.get(
                    "INDIA_PILOT_CUMULATIVE_LOSS_LIMIT_INR", defaults.cumulative_loss_limit_inr)),
            )
        except (TypeError, ValueError):
            raise ValueError("India pilot limits must be valid numeric values") from None

    def __post_init__(self) -> None:
        for name in ("capital_allocation_inr", "max_position_value_inr",
                     "daily_loss_limit_inr", "cumulative_loss_limit_inr",
                     "max_simultaneous_exposure_inr", "minimum_capital_reserve_inr"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite amount")
        if self.max_position_value_inr > self.capital_allocation_inr:
            raise ValueError("position cap cannot exceed pilot capital")
        if self.max_simultaneous_exposure_inr > self.capital_allocation_inr:
            raise ValueError("maximum exposure cannot exceed pilot capital allocation")
        if self.max_simultaneous_exposure_inr + self.minimum_capital_reserve_inr \
                > self.capital_allocation_inr:
            raise ValueError("maximum exposure plus minimum reserve cannot exceed allocation")
        for name in ("max_concurrent_positions", "max_trades_per_day"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("position and daily trade caps must be positive integers")
        if self.allow_leverage or self.allow_derivatives or self.allow_short_selling:
            raise ValueError("initial India pilot cannot use leverage, derivatives or shorts")

    def validate_entry(self, *, value_inr: float, available_funds_inr: float,
                       open_positions: int, trades_today: int,
                       daily_realized_loss_inr: float,
                       cumulative_pilot_loss_inr: float,
                       currently_allocated_capital_inr: float = 0.0,
                       pending_entry_exposure_inr: float = 0.0,
                       daily_unrealized_loss_inr: float = 0.0,
                       daily_charges_inr: float = 0.0,
                       upfront_estimated_charges_inr: float = 0.0) -> None:
        failures = []
        numeric = (value_inr, available_funds_inr, daily_realized_loss_inr,
                   cumulative_pilot_loss_inr, currently_allocated_capital_inr,
                   pending_entry_exposure_inr, daily_unrealized_loss_inr,
                   daily_charges_inr, upfront_estimated_charges_inr)
        if any(isinstance(item, bool) or not isinstance(item, (int, float))
               or not isfinite(item) for item in numeric):
            raise IndiaLiveBlocked("pilot risk inputs must be finite numeric values")
        if any(item < 0 for item in (available_funds_inr, daily_realized_loss_inr,
                cumulative_pilot_loss_inr, currently_allocated_capital_inr,
                pending_entry_exposure_inr, daily_unrealized_loss_inr, daily_charges_inr,
                upfront_estimated_charges_inr)):
            raise IndiaLiveBlocked("pilot funds, exposure and loss inputs cannot be negative")
        if any(isinstance(item, bool) or not isinstance(item, int) or item < 0
               for item in (open_positions, trades_today)):
            raise IndiaLiveBlocked("pilot position and trade counts must be non-negative integers")
        if value_inr <= 0 or value_inr > self.max_position_value_inr:
            failures.append(f"position value exceeds INR {self.max_position_value_inr:,.0f} pilot cap")
        if available_funds_inr < 0 or currently_allocated_capital_inr < 0 \
                or pending_entry_exposure_inr < 0 \
                or (value_inr + upfront_estimated_charges_inr
                    + self.minimum_capital_reserve_inr > available_funds_inr) \
                or currently_allocated_capital_inr + value_inr > self.capital_allocation_inr:
            failures.append("insufficient available funds/reserve or pilot allocation")
        if currently_allocated_capital_inr + pending_entry_exposure_inr + value_inr \
                > self.max_simultaneous_exposure_inr:
            failures.append("maximum simultaneous capital exposure exceeded")
        if open_positions >= self.max_concurrent_positions:
            failures.append("concurrent position limit reached")
        if trades_today >= self.max_trades_per_day:
            failures.append("daily trade limit reached")
        if daily_realized_loss_inr + daily_unrealized_loss_inr + daily_charges_inr \
                >= self.daily_loss_limit_inr:
            failures.append("daily loss limit reached")
        if cumulative_pilot_loss_inr >= self.cumulative_loss_limit_inr:
            failures.append("cumulative pilot loss limit reached")
        if failures:
            raise IndiaLiveBlocked("; ".join(failures))


def pending_approval_identity(candidate_id: str, strategy_version: str) -> str:
    """Deterministic approval key supports duplicate prevention across process restarts."""
    import hashlib
    if not candidate_id.strip() or not strategy_version.strip():
        raise ValueError("candidate_id and strategy_version are required")
    return hashlib.sha256(f"{candidate_id}\0{strategy_version}".encode()).hexdigest()
