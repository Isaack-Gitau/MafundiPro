from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

RefundStatus = Literal["pending", "paid_out", "cancelled"]


class WorkerSubscriptionRefundCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_id: UUID
    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A refund reason is required.")
        return normalized


class WorkerSubscriptionRefundPayout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payout_reference: str = Field(min_length=1, max_length=160)

    @field_validator("payout_reference")
    @classmethod
    def normalize_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A payout reference is required.")
        return normalized


class WorkerSubscriptionRefundCancellation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cancellation_reason: str = Field(min_length=1, max_length=2000)

    @field_validator("cancellation_reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A cancellation reason is required.")
        return normalized


class WorkerSubscriptionRefundRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    period_id: UUID
    payment_id: UUID
    user_id: UUID

    worker_full_name: str
    worker_username: str

    period_starts_at: datetime
    period_ends_at: datetime
    period_grace_period_days: int

    payment_provider: str
    payment_environment: str
    payment_provider_reference: str | None

    amount: Decimal
    currency_code: str
    reason: str
    status: RefundStatus

    initiated_by_user_id: UUID
    payout_reference: str | None
    paid_out_at: datetime | None
    paid_out_by_user_id: UUID | None

    cancellation_reason: str | None
    cancelled_at: datetime | None
    cancelled_by_user_id: UUID | None

    created_at: datetime
    updated_at: datetime
