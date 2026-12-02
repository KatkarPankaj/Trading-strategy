"""Request schemas: strict validation at the API boundary."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Literal
from uuid import UUID

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core.models import OrderSide, OrderType, TradeIntent
from ..core.research import ResearchEvidence
from ..core.risk import OrderIntent

_ID = r"^[A-Za-z0-9:._\-^=&]+$"


class PaperExperimentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    experiment_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    start_date: date
    duration_days: int = Field(default=30, ge=1, le=366, strict=True)
    benchmark_instrument_id: str = Field(min_length=1, max_length=128, pattern=_ID)
    operator: str = Field(min_length=1, max_length=64)
    acceptance_policy_ref: str = Field(min_length=1, max_length=256)


class WatchInstrumentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: str = Field(min_length=1, max_length=128, pattern=_ID)


class StrategyLabProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot_id: str = Field(min_length=1, max_length=128, pattern=_ID)


class StrategyLabEvaluationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: datetime
    end: datetime
    commission_rate: float = Field(default=.001, gt=0, le=.01, allow_inf_nan=False)
    slippage_bps: float = Field(default=5, gt=0, le=100, allow_inf_nan=False)
    evaluation_kind: Literal["HISTORICAL", "POST_PROPOSAL_HOLDOUT"] = "HISTORICAL"

    @field_validator("start", "end")
    @classmethod
    def aware_dates(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("evaluation dates must be timezone-aware")
        return value


class StrategyLabTransitionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    target: Literal["APPROVED_FOR_PAPER", "ACTIVE_FOR_PAPER", "PAUSED", "RETIRED"]
    operator: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=1000)
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    acknowledge_selection_bias: bool = Field(default=False, strict=True)

class StrategyComparisonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_ids: list[str] = Field(min_length=1, max_length=8)
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def aware_dates(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("comparison dates must be timezone-aware")
        return value

    @field_validator("proposal_ids")
    @classmethod
    def version_ids(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values) or any(not re.fullmatch(r"[0-9a-f]{64}", v) for v in values):
            raise ValueError("comparison requires unique immutable proposal hashes")
        return values


class ProspectiveDatasetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: datetime
    train_end: datetime
    validation_end: datetime
    test_end: datetime
    final_end: datetime
    embargo_hours: int = Field(default=24, ge=1, le=720, strict=True)

    @field_validator("as_of", "train_end", "validation_end", "test_end", "final_end")
    @classmethod
    def aware_boundaries(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("dataset boundaries must be timezone-aware")
        return value


class PersonalResearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    universe_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=_ID)
    selected_market: str | None = Field(default=None, min_length=1, max_length=16, pattern=r"^[A-Za-z0-9_-]+$")
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    strategy_name: str = Field(default="orb_vwap", min_length=1, max_length=64, pattern=_ID)
    top_n: int = Field(default=25, ge=1, le=25)
    as_of: datetime | None = None

    @field_validator("as_of", mode="before")
    @classmethod
    def aware_as_of(cls, value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        return value


def _price() -> Any:
    return Field(default=None, gt=0, allow_inf_nan=False)


class AuditBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    technical_signals: dict[str, Any] = Field(
        default_factory=dict, max_length=50)
    news_signals: dict[str, Any] = Field(default_factory=dict, max_length=50)
    ai_analysis_ids: list[str] = Field(default_factory=list, max_length=20)
    strategy_decision_id: str | None = Field(default=None, max_length=64)
    sizing: dict[str, Any] = Field(default_factory=dict, max_length=50)
    data_reference: str | None = Field(default=None, max_length=200)
    exit_reason: str | None = Field(default=None, max_length=64)


class OrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_order_id: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    instrument_id: str = Field(min_length=1, max_length=64, pattern=_ID)
    side: OrderSide
    quantity: int = Field(gt=0, le=1_000_000_000)
    order_type: OrderType
    strategy: str = Field(min_length=1, max_length=64)
    limit_price: float | None = _price()
    stop_price: float | None = _price()
    stop_loss: float | None = _price()
    take_profit: float | None = _price()
    signal_id: UUID | None = None
    intent: OrderIntent = OrderIntent.ENTRY
    trade_intent: TradeIntent | None = None
    market_regime: str | None = Field(
        default=None, max_length=32, pattern=r"^[A-Z_]+$")
    parameters_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$")
    audit: AuditBody | None = None

    @model_validator(mode="after")
    def explicit_trade_intent(self) -> "OrderBody":
        intent = self.trade_intent
        if intent is None:
            if self.side is OrderSide.SELL and self.intent is OrderIntent.ENTRY:
                raise ValueError(
                    "a SELL entry is ambiguous: set trade_intent to SHORT_SELL "
                    "(or use intent EXIT with SELL_TO_CLOSE to close a long)")
            return self
        if not intent.is_executable:
            raise ValueError("NO_TRADE cannot be submitted as an order")
        if intent.order_side is not self.side:
            raise ValueError(f"trade_intent {intent.value} contradicts side {self.side.value}")
        if intent.is_exit != (self.intent is OrderIntent.EXIT):
            raise ValueError(f"trade_intent {intent.value} contradicts intent {self.intent.value}")
        return self


class ResearchEvidenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    component: Literal[
        "volume", "momentum", "sector", "news", "fundamental", "history", "regime"]
    score: float = Field(ge=-1, le=1, allow_inf_nan=False)
    observed_at: datetime
    source: str = Field(min_length=1, max_length=256)
    history_trades: int = Field(default=0, ge=0)
    max_age_seconds: int | None = Field(default=None, gt=0, le=31_536_000)

    @field_validator("observed_at")
    @classmethod
    def require_aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        return value

    def to_domain(self, instrument_id: str) -> ResearchEvidence:
        return ResearchEvidence(
            instrument_id=instrument_id,
            component=self.component,
            score=self.score,
            observed_at=self.observed_at,
            source=self.source,
            history_trades=self.history_trades,
            max_age=timedelta(seconds=self.max_age_seconds)
            if self.max_age_seconds is not None else None,
        )


class ResearchRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrument_id: str = Field(min_length=1, max_length=64, pattern=_ID)
    as_of: datetime | None = None
    evidence: list[ResearchEvidenceBody] = Field(default_factory=list, max_length=8)

    @field_validator("as_of")
    @classmethod
    def require_aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("as_of must be timezone-aware")
        return value


class CandidateResearchRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scan_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    as_of: datetime | None = None
    limit: int | None = Field(default=None, ge=1, strict=True)

    @field_validator("as_of")
    @classmethod
    def require_aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("as_of must be timezone-aware")
        return value


class AutonomousResearchRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    idempotency_key: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    mode: Literal["PAPER", "LIVE"] = "PAPER"
    as_of: datetime | None = None
    top_n: int | None = Field(default=None, ge=1, strict=True)

    @field_validator("as_of")
    @classmethod
    def require_aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("as_of must be timezone-aware")
        return value


class AutonomousPaperCycleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_id: str = Field(
        min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    idempotency_key: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    operator: str = Field(min_length=1, max_length=64)
    as_of: datetime | None = None
    top_n: int | None = Field(default=None, ge=1, strict=True)

    @field_validator("operator")
    @classmethod
    def non_blank_operator(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("operator must not be blank")
        return value

    @field_validator("as_of")
    @classmethod
    def require_aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (
            value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError("as_of must be timezone-aware")
        return value


class SignalGenerationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evaluation_as_of: datetime

    @field_validator("evaluation_as_of")
    @classmethod
    def require_aware_evaluation_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("evaluation_as_of must be timezone-aware")
        return value


class TradeProposalRiskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evaluation_as_of: datetime | None = None

    @field_validator("evaluation_as_of")
    @classmethod
    def require_aware_evaluation_timestamp(
        cls, value: datetime | None,
    ) -> datetime | None:
        if value is not None and (
            value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError("evaluation_as_of must be timezone-aware")
        return value


class OpportunityRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrument_ids: list[str] = Field(min_length=1, max_length=10)
    as_of: datetime

    @field_validator("instrument_ids")
    @classmethod
    def unique_instruments(cls, value: list[str]) -> list[str]:
        if any(not instrument_id.strip() or len(instrument_id) > 64
               or not re.fullmatch(_ID, instrument_id)
               for instrument_id in value):
            raise ValueError("instrument_ids contains an invalid instrument identifier")
        if len(set(value)) != len(value):
            raise ValueError("instrument_ids must not contain duplicates")
        return value

    @field_validator("as_of")
    @classmethod
    def require_aware_as_of(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        return value


class ScannerRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    universe_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    mode: Literal["RESEARCH", "PAPER"] = "RESEARCH"
    top_n: int | None = Field(default=None, ge=1, strict=True)
    as_of: datetime | None = None

    @field_validator("as_of")
    @classmethod
    def require_aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("as_of must be timezone-aware")
        return value


class ProposalSubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str = Field(min_length=1, max_length=64)
    sizing_mode: Literal["AUTOMATIC_SIZING", "MANUAL_OVERRIDE"] = "AUTOMATIC_SIZING"
    quantity: int | None = Field(default=None, gt=0, le=1_000_000_000, strict=True)

    @field_validator("operator")
    @classmethod
    def non_blank_operator(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("operator must not be blank")
        return value

    @model_validator(mode="after")
    def validate_sizing_selection(self) -> "ProposalSubmitBody":
        if self.sizing_mode == "AUTOMATIC_SIZING" and self.quantity is not None:
            raise ValueError("quantity must not be supplied for AUTOMATIC_SIZING")
        if self.sizing_mode == "MANUAL_OVERRIDE" and self.quantity is None:
            raise ValueError("MANUAL_OVERRIDE requires quantity")
        return self


class IndiaLiveApprovalDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator: str = Field(min_length=1, max_length=64)
    note: str = Field(min_length=1, max_length=500)

    @field_validator("operator", "note")
    @classmethod
    def non_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class IndiaPriorDayEntryEvidenceBody(IndiaLiveApprovalDecisionBody):
    broker_order_id: str = Field(pattern=r"^[0-9]{1,32}$")
    broker_tag: str = Field(pattern=r"^c[0-9a-f]{19}$")
    instrument_id: str = Field(pattern=r"^XNSE:[A-Z0-9&-]{1,30}$")
    session_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    quantity: int = Field(gt=0, strict=True)
    filled_quantity: Literal[0]
    status: Literal["CANCELLED", "REJECTED"]
    validity: Literal["DAY"]
    side: Literal["BUY"]
    product: Literal["CNC"]
    order_export_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    trade_export_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    contract_note_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    ownership_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class IndiaArchivedTerminalOrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broker_order_id: str = Field(pattern=r"^[0-9]{1,32}$")
    broker_tag: str = Field(pattern=r"^c[0-9a-f]{19}$")
    status: Literal["CANCELLED", "REJECTED"]
    filled_quantity: int = Field(ge=0, strict=True)


class IndiaPriorSessionExposureEvidenceBody(IndiaLiveApprovalDecisionBody):
    broker_order_id: str = Field(pattern=r"^[0-9]{1,32}$")
    broker_tag: str = Field(pattern=r"^c[0-9a-f]{19}$")
    remaining_quantity: int = Field(gt=0, strict=True)
    entry_trade_ids: list[str] = Field(min_length=1, max_length=500)
    exit_trade_ids: list[str] = Field(max_length=500)
    order_export_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    trade_export_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    contract_note_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    ownership_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    broker_account_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    archived_terminal_orders: list[IndiaArchivedTerminalOrderBody] | None = Field(default=None, max_length=100)


class IndiaLiveConfirmedChargesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trade_id: str = Field(min_length=1, max_length=100)
    broker_order_id: str = Field(min_length=1, max_length=100)
    charges: float = Field(ge=0, allow_inf_nan=False)
    operator: str = Field(min_length=1, max_length=64)
    source_reference: str = Field(min_length=1, max_length=120)


class ResumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str = Field(min_length=1, max_length=64)
    note: str = Field(min_length=1, max_length=500)
    acknowledged: list[str] = Field(default_factory=list, max_length=100)


class PaperLoopControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    entries_enabled: bool = Field(strict=True)
    operator: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=500)


class KillTriggerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=200)
    cancel_open_orders: bool = False


class KillResetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str = Field(min_length=1, max_length=64)
    note: str = Field(min_length=1, max_length=500)
    override: bool = False


class IndiaCandidateWatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trigger_price: float = Field(gt=0, allow_inf_nan=False)
