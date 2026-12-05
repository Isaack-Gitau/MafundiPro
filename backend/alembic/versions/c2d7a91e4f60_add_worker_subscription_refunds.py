"""Add worker subscription refund history

Revision ID: c2d7a91e4f60
Revises: 6b8f2d4a91c7
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c2d7a91e4f60"
down_revision: str | Sequence[str] | None = "6b8f2d4a91c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the immutable worker subscription refund history table."""
    op.create_unique_constraint(
        "uq_worker_subscription_periods_id_user_payment",
        "worker_subscription_periods",
        ["id", "user_id", "payment_id"],
    )

    op.create_table(
        "worker_subscription_refunds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False),
        sa.Column("reason", sa.String(length=2000), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("initiated_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("payout_reference", sa.String(length=160), nullable=True),
        sa.Column("paid_out_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_out_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("cancellation_reason", sa.String(length=2000), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by_user_id", sa.Uuid(), nullable=True),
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
            "status IN ('pending', 'paid_out', 'cancelled')",
            name="ck_worker_subscription_refunds_status",
        ),
        sa.CheckConstraint(
            "amount > 0",
            name="ck_worker_subscription_refunds_amount",
        ),
        sa.CheckConstraint(
            "length(currency_code) = 3",
            name="ck_worker_subscription_refunds_currency",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_worker_subscription_refunds_reason",
        ),
        sa.CheckConstraint(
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
        sa.CheckConstraint(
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
        sa.CheckConstraint(
            "cancellation_reason IS NULL OR length(btrim(cancellation_reason)) > 0",
            name="ck_worker_subscription_refunds_cancellation_reason",
        ),
        sa.ForeignKeyConstraint(
            ["period_id", "user_id", "payment_id"],
            [
                "worker_subscription_periods.id",
                "worker_subscription_periods.user_id",
                "worker_subscription_periods.payment_id",
            ],
            ondelete="RESTRICT",
            name="fk_worker_subscription_refunds_period_user_payment",
        ),
        sa.ForeignKeyConstraint(
            ["initiated_by_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
            name="fk_worker_subscription_refunds_initiated_by",
        ),
        sa.ForeignKeyConstraint(
            ["paid_out_by_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
            name="fk_worker_subscription_refunds_paid_out_by",
        ),
        sa.ForeignKeyConstraint(
            ["cancelled_by_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
            name="fk_worker_subscription_refunds_cancelled_by",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "period_id",
            name="uq_worker_subscription_refunds_period",
        ),
        sa.UniqueConstraint(
            "payment_id",
            name="uq_worker_subscription_refunds_payment",
        ),
    )
    op.create_index(
        "ix_worker_subscription_refunds_user_created",
        "worker_subscription_refunds",
        ["user_id", "created_at"],
    )


def downgrade() -> None:
    """Refuse to discard refund history."""
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT count(*) FROM worker_subscription_refunds")).scalar_one()

    if rows:
        raise RuntimeError("Cannot downgrade: worker subscription refund history exists.")

    op.drop_index(
        "ix_worker_subscription_refunds_user_created",
        table_name="worker_subscription_refunds",
    )
    op.drop_table("worker_subscription_refunds")
    op.drop_constraint(
        "uq_worker_subscription_periods_id_user_payment",
        "worker_subscription_periods",
        type_="unique",
    )
