from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    and_,
    column,
    func,
    literal_column,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class WorkerSubscriptionSettings(Base):
    """Store administrator-managed worker subscription pricing and durations."""

    __tablename__ = "worker_subscription_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_worker_subscription_settings_singleton"),
        CheckConstraint(
            "subscription_price BETWEEN 1.00 AND 100000.00",
            name="ck_worker_subscription_settings_price",
        ),
        CheckConstraint(
            "subscription_duration_days BETWEEN 1 AND 365",
            name="ck_worker_subscription_settings_duration",
        ),
        CheckConstraint(
            "grace_period_days BETWEEN 0 AND 30",
            name="ck_worker_subscription_settings_grace",
        ),
        CheckConstraint(
            "length(currency_code) = 3", name="ck_worker_subscription_settings_currency"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    subscription_price: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("50.00"),
        server_default=text("50.00"),
    )
    subscription_duration_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=30,
        server_default=text("30"),
    )
    grace_period_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=2,
        server_default=text("2"),
    )
    currency_code: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="KES",
        server_default=text("'KES'"),
    )
    updated_by_user_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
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


class WorkerSubscriptionSettingChange(Base):
    """Record an auditable change to worker subscription settings."""

    __tablename__ = "worker_subscription_setting_changes"
    __table_args__ = (
        CheckConstraint(
            "setting_name IN ("
            "'subscription_price', 'subscription_duration_days', 'grace_period_days'"
            ")",
            name="ck_worker_subscription_setting_changes_name",
        ),
        CheckConstraint(
            "source IN ('cli', 'admin')",
            name="ck_worker_subscription_setting_changes_source",
        ),
        CheckConstraint(
            "source != 'admin' OR changed_by_user_id IS NOT NULL",
            name="ck_worker_subscription_setting_changes_admin_actor",
        ),
        CheckConstraint(
            or_(
                and_(
                    column("setting_name") == literal_column("'subscription_price'"),
                    column("old_value") >= literal_column("1.00"),
                    column("old_value") <= literal_column("100000.00"),
                    column("new_value") >= literal_column("1.00"),
                    column("new_value") <= literal_column("100000.00"),
                ),
                and_(
                    column("setting_name") == literal_column("'subscription_duration_days'"),
                    and_(
                        column("old_value") >= literal_column("1"),
                        column("old_value") <= literal_column("365"),
                        column("old_value") == func.trunc(column("old_value")),
                    ),
                    and_(
                        column("new_value") >= literal_column("1"),
                        column("new_value") <= literal_column("365"),
                        column("new_value") == func.trunc(column("new_value")),
                    ),
                ),
                and_(
                    column("setting_name") == literal_column("'grace_period_days'"),
                    and_(
                        column("old_value") >= literal_column("0"),
                        column("old_value") <= literal_column("30"),
                        column("old_value") == func.trunc(column("old_value")),
                    ),
                    and_(
                        column("new_value") >= literal_column("0"),
                        column("new_value") <= literal_column("30"),
                        column("new_value") == func.trunc(column("new_value")),
                    ),
                ),
            ),
            name="ck_worker_subscription_setting_changes_values",
        ),
        Index(
            "ix_worker_subscription_setting_changes_created",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    setting_name: Mapped[str] = mapped_column(String(40), nullable=False)
    old_value: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    new_value: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    changed_by_user_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class WorkerSubscription(Base):
    """Track the current subscription entitlement for one user."""

    __tablename__ = "worker_subscriptions"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_worker_subscriptions_user_id"),
        UniqueConstraint(
            "id",
            "user_id",
            name="uq_worker_subscriptions_id_user_id",
        ),
        CheckConstraint(
            "paid_through_at IS NULL OR paid_through_at >= created_at",
            name="ck_worker_subscriptions_paid_through",
        ),
        Index("ix_worker_subscriptions_paid_through", "paid_through_at"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    paid_through_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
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


class WorkerSubscriptionPayment(Base):
    """Represent an independent payment for a worker subscription."""

    __tablename__ = "worker_subscription_payments"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            name="uq_worker_subscription_payments_id_user_id",
        ),
        CheckConstraint(
            "status IN ('pending', 'succeeded', 'failed', 'cancelled')",
            name="ck_worker_subscription_payments_status",
        ),
        CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_worker_subscription_payments_environment",
        ),
        CheckConstraint(
            "amount BETWEEN 1.00 AND 100000.00",
            name="ck_worker_subscription_payments_amount",
        ),
        CheckConstraint(
            "length(currency_code) = 3",
            name="ck_worker_subscription_payments_currency",
        ),
        CheckConstraint(
            "subscription_duration_days BETWEEN 1 AND 365",
            name="ck_worker_subscription_payments_duration",
        ),
        CheckConstraint(
            "grace_period_days BETWEEN 0 AND 30",
            name="ck_worker_subscription_payments_grace",
        ),
        CheckConstraint(
            "status <> 'succeeded' OR verified_at IS NOT NULL",
            name="ck_worker_subscription_payments_success_requires_verification",
        ),
        Index(
            "uq_worker_subscription_payments_provider_reference",
            "provider",
            "provider_environment",
            "provider_reference",
            unique=True,
            postgresql_where=text("provider_reference IS NOT NULL"),
        ),
        Index(
            "uq_worker_subscription_payments_one_pending_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_worker_subscription_payments_user_created",
            "user_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_environment: Mapped[str] = mapped_column(
        String(12),
        nullable=False,
        default="sandbox",
        server_default=text("'sandbox'"),
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
    )
    provider_reference: Mapped[str | None] = mapped_column(
        String(160),
        nullable=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    subscription_duration_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    grace_period_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    payer_phone: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_metadata: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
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


class WorkerSubscriptionPeriod(Base):
    """Record one immutable subscription period granted by a verified payment."""

    __tablename__ = "worker_subscription_periods"
    __table_args__ = (
        UniqueConstraint(
            "payment_id",
            name="uq_worker_subscription_periods_payment_id",
        ),
        UniqueConstraint(
            "id",
            "user_id",
            "payment_id",
            name="uq_worker_subscription_periods_id_user_payment",
        ),
        ForeignKeyConstraint(
            ["subscription_id", "user_id"],
            ["worker_subscriptions.id", "worker_subscriptions.user_id"],
            ondelete="RESTRICT",
            name="fk_worker_subscription_periods_subscription_user",
        ),
        ForeignKeyConstraint(
            ["payment_id", "user_id"],
            [
                "worker_subscription_payments.id",
                "worker_subscription_payments.user_id",
            ],
            ondelete="RESTRICT",
            name="fk_worker_subscription_periods_payment_user",
        ),
        CheckConstraint(
            "ends_at > starts_at",
            name="ck_worker_subscription_periods_date_order",
        ),
        CheckConstraint(
            "grace_period_days BETWEEN 0 AND 30",
            name="ck_worker_subscription_periods_grace",
        ),
        Index(
            "ix_worker_subscription_periods_subscription_start",
            "subscription_id",
            "starts_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    subscription_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )
    payment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
    )
    starts_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    grace_period_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class WorkerSubscriptionPaymentOutbox(Base):
    """Track durable worker subscription payment initiation work."""

    __tablename__ = "worker_subscription_payment_outbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'processing', 'submitted', 'failed', 'uncertain')",
            name="ck_worker_subscription_payment_outbox_status",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_worker_subscription_payment_outbox_attempts",
        ),
        CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_worker_subscription_payment_outbox_claim",
        ),
        Index(
            "ix_worker_subscription_payment_outbox_dispatch",
            "status",
            "available_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    payment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("worker_subscription_payments.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="queued",
        server_default=text("'queued'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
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


class WorkerSubscriptionCallbackInbox(Base):
    """Retain worker subscription provider callbacks until safely processed."""

    __tablename__ = "worker_subscription_callback_inbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'processing', 'processed', 'unmatched', 'failed')",
            name="ck_worker_subscription_callback_inbox_status",
        ),
        CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_worker_subscription_callback_inbox_environment",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_worker_subscription_callback_inbox_attempts",
        ),
        CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_worker_subscription_callback_inbox_claim",
        ),
        CheckConstraint(
            "(status = 'processed') = (processed_at IS NOT NULL)",
            name="ck_worker_subscription_callback_inbox_processed_at",
        ),
        Index(
            "ix_worker_subscription_callback_inbox_dispatch",
            "status",
            "available_at",
        ),
        Index(
            "uq_worker_subscription_callback_inbox_provider_reference",
            "provider",
            "provider_environment",
            "provider_reference",
            unique=True,
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    payment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("worker_subscription_payments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_environment: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_reference: Mapped[str] = mapped_column(String(160), nullable=False)
    callback_data: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="received",
        server_default=text("'received'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class WorkerSubscriptionPaymentEvent(Base):
    """Record a worker subscription payment callback or provider status query."""

    __tablename__ = "worker_subscription_payment_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('callback', 'status_query')",
            name="ck_worker_subscription_payment_events_type",
        ),
        Index(
            "ix_worker_subscription_payment_events_payment_created",
            "payment_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    payment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("worker_subscription_payments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
