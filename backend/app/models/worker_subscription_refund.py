from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class WorkerSubscriptionRefund(Base):
    """Retain the administrative refund lifecycle for a worker subscription period."""

    __tablename__ = "worker_subscription_refunds"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'paid_out', 'cancelled')",
            name="ck_worker_subscription_refunds_status",
        ),
        CheckConstraint(
            "amount > 0",
            name="ck_worker_subscription_refunds_amount",
        ),
        CheckConstraint(
            "length(currency_code) = 3",
            name="ck_worker_subscription_refunds_currency",
        ),
        CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_worker_subscription_refunds_reason",
        ),
        CheckConstraint(
            "("
            "(status = 'paid_out' AND payout_reference IS NOT NULL "
            "AND length(btrim(payout_reference)) > 0 "
            "AND paid_out_at IS NOT NULL AND paid_out_by_user_id IS NOT NULL)"
            " OR "
            "(status <> 'paid_out' AND payout_reference IS NULL "
            "AND paid_out_at IS NULL AND paid_out_by_user_id IS NULL)"
            ")",
            name="ck_worker_subscription_refunds_paid_out_details",
        ),
        CheckConstraint(
            "("
            "(status = 'cancelled' AND cancellation_reason IS NOT NULL "
            "AND length(btrim(cancellation_reason)) > 0 "
            "AND cancelled_at IS NOT NULL AND cancelled_by_user_id IS NOT NULL)"
            " OR "
            "(status <> 'cancelled' AND cancellation_reason IS NULL "
            "AND cancelled_at IS NULL AND cancelled_by_user_id IS NULL)"
            ")",
            name="ck_worker_subscription_refunds_cancellation_details",
        ),
        CheckConstraint(
            "cancellation_reason IS NULL OR length(btrim(cancellation_reason)) > 0",
            name="ck_worker_subscription_refunds_cancellation_reason",
        ),
        Index(
            "ix_worker_subscription_refunds_user_created",
            "user_id",
            "created_at",
        ),
        ForeignKeyConstraint(
            ["period_id", "user_id", "payment_id"],
            [
                "worker_subscription_periods.id",
                "worker_subscription_periods.user_id",
                "worker_subscription_periods.payment_id",
            ],
            ondelete="RESTRICT",
            name="fk_worker_subscription_refunds_period_user_payment",
        ),
        UniqueConstraint(
            "period_id",
            name="uq_worker_subscription_refunds_period",
        ),
        UniqueConstraint(
            "payment_id",
            name="uq_worker_subscription_refunds_payment",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    period_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )
    payment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    reason: Mapped[str] = mapped_column(String(2000), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    initiated_by_user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    payout_reference: Mapped[str | None] = mapped_column(
        String(160),
        nullable=True,
    )
    paid_out_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    paid_out_by_user_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    cancellation_reason: Mapped[str | None] = mapped_column(
        String(2000),
        nullable=True,
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    cancelled_by_user_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
