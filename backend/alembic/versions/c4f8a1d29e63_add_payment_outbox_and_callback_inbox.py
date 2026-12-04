"""Add durable payment initiation and callback inboxes.

Revision ID: c4f8a1d29e63
Revises: 2abbb8f6b7f7
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "c4f8a1d29e63"
down_revision: str | Sequence[str] | None = "2abbb8f6b7f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create durable payment submission and callback work tables."""
    op.drop_index(
        "uq_payments_provider_reference",
        table_name="payments",
    )
    op.create_index(
        "uq_payments_provider_reference",
        "payments",
        ["provider", "provider_environment", "provider_reference"],
        unique=True,
        postgresql_where=sa.text("provider_reference IS NOT NULL"),
    )

    op.create_table(
        "payment_initiation_outbox",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("payment_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'queued'"),
            nullable=False,
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'processing', 'submitted', 'failed', 'uncertain')",
            name="ck_payment_initiation_outbox_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_payment_initiation_outbox_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_payment_initiation_outbox_claim",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payments.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("payment_id"),
    )
    op.create_index(
        "ix_payment_initiation_outbox_dispatch",
        "payment_initiation_outbox",
        ["status", "available_at"],
        unique=False,
    )

    op.create_table(
        "payment_callback_inbox",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("payment_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column("provider_environment", sa.String(length=20), nullable=False),
        sa.Column("provider_reference", sa.String(length=160), nullable=False),
        sa.Column(
            "callback_data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'received'"),
            nullable=False,
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.CheckConstraint(
            "status IN ('received', 'processing', 'processed', 'unmatched', 'failed')",
            name="ck_payment_callback_inbox_status",
        ),
        sa.CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_payment_callback_inbox_environment",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_payment_callback_inbox_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_payment_callback_inbox_claim",
        ),
        sa.CheckConstraint(
            "(status = 'processed') = (processed_at IS NOT NULL)",
            name="ck_payment_callback_inbox_processed_at",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payments.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_payment_callback_inbox_dispatch",
        "payment_callback_inbox",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "ix_payment_callback_inbox_provider_reference",
        "payment_callback_inbox",
        ["provider", "provider_environment", "provider_reference"],
        unique=False,
    )


def downgrade() -> None:
    """Refuse to discard payment dispatch or callback history."""
    bind = op.get_bind()

    duplicate_reference = bind.execute(
        sa.text(
            """
            SELECT 1
            FROM payments
            WHERE provider_reference IS NOT NULL
            GROUP BY provider, provider_reference
            HAVING count(*) > 1
            LIMIT 1
            """
        )
    ).first()

    if duplicate_reference:
        raise RuntimeError(
            "Cannot downgrade: payment provider references would violate "
            "the previous provider/reference uniqueness constraint."
        )

    outbox_rows = bind.execute(
        sa.text("SELECT count(*) FROM payment_initiation_outbox")
    ).scalar_one()
    inbox_rows = bind.execute(sa.text("SELECT count(*) FROM payment_callback_inbox")).scalar_one()

    if outbox_rows or inbox_rows:
        raise RuntimeError("Cannot downgrade: payment initiation or callback inbox history exists.")

    op.drop_index(
        "ix_payment_callback_inbox_provider_reference",
        table_name="payment_callback_inbox",
    )
    op.drop_index(
        "ix_payment_callback_inbox_dispatch",
        table_name="payment_callback_inbox",
    )
    op.drop_table("payment_callback_inbox")

    op.drop_index(
        "ix_payment_initiation_outbox_dispatch",
        table_name="payment_initiation_outbox",
    )
    op.drop_table("payment_initiation_outbox")

    op.drop_index(
        "uq_payments_provider_reference",
        table_name="payments",
    )
    op.create_index(
        "uq_payments_provider_reference",
        "payments",
        ["provider", "provider_reference"],
        unique=True,
        postgresql_where=sa.text("provider_reference IS NOT NULL"),
    )
