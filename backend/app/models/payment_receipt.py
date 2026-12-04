from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class PaymentReceipt(Base):
    """Reserve a verified provider receipt across all payment workflows."""

    __tablename__ = "payment_receipt_registry"
    __table_args__ = (
        CheckConstraint(
            "workflow IN ('employer', 'worker')",
            name="ck_payment_receipt_registry_workflow",
        ),
        CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_payment_receipt_registry_environment",
        ),
        UniqueConstraint(
            "provider",
            "provider_environment",
            "receipt_number",
            name="uq_payment_receipt_registry_provider_receipt",
        ),
        UniqueConstraint(
            "workflow",
            "payment_id",
            name="uq_payment_receipt_registry_workflow_payment",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    workflow: Mapped[str] = mapped_column(String(20), nullable=False)
    payment_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_environment: Mapped[str] = mapped_column(String(20), nullable=False)
    receipt_number: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
