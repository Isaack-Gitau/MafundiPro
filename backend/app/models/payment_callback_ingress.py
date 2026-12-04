from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class PaymentCallbackIngress(Base):
    """Durably receive and route provider callbacks to payment workflows."""

    __tablename__ = "payment_callback_ingress"
    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'processing', 'unmatched', 'routed', 'failed')",
            name="ck_payment_callback_ingress_status",
        ),
        CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_payment_callback_ingress_environment",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_payment_callback_ingress_attempts",
        ),
        CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_payment_callback_ingress_claim",
        ),
        CheckConstraint(
            "(status = 'routed') = (routed_at IS NOT NULL)",
            name="ck_payment_callback_ingress_routed_at",
        ),
        CheckConstraint(
            "(target_workflow IS NULL) = (target_payment_id IS NULL)",
            name="ck_payment_callback_ingress_target_pair",
        ),
        CheckConstraint(
            "target_workflow IS NULL OR target_workflow IN ('employer', 'worker')",
            name="ck_payment_callback_ingress_target_workflow",
        ),
        CheckConstraint(
            "(status = 'routed') = (target_payment_id IS NOT NULL)",
            name="ck_payment_callback_ingress_routed_target",
        ),
        Index(
            "ix_payment_callback_ingress_dispatch",
            "status",
            "available_at",
        ),
        Index(
            "uq_payment_callback_ingress_provider_reference",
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
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_environment: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )
    provider_reference: Mapped[str] = mapped_column(
        String(160),
        nullable=False,
    )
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
    target_workflow: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
    )
    # Deliberately has no FK: this UUID belongs to one of two workflow tables.
    target_payment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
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
    routed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )
