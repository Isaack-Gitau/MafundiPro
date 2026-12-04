"""add shared payment receipt registry

Revision ID: 6b8f2d4a91c7
Revises: 541949389542
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "6b8f2d4a91c7"
down_revision: str | Sequence[str] | None = "541949389542"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the shared receipt registry and import existing employer receipts."""
    op.create_table(
        "payment_receipt_registry",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workflow", sa.String(length=20), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column("provider_environment", sa.String(length=20), nullable=False),
        sa.Column("receipt_number", sa.String(length=40), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "workflow IN ('employer', 'worker')",
            name="ck_payment_receipt_registry_workflow",
        ),
        sa.CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_payment_receipt_registry_environment",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "provider_environment",
            "receipt_number",
            name="uq_payment_receipt_registry_provider_receipt",
        ),
        sa.UniqueConstraint(
            "workflow",
            "payment_id",
            name="uq_payment_receipt_registry_workflow_payment",
        ),
    )

    op.execute(
        sa.text(
            """
            INSERT INTO payment_receipt_registry (
                id,
                workflow,
                payment_id,
                provider,
                provider_environment,
                receipt_number,
                created_at
            )
            SELECT
                gen_random_uuid(),
                'employer',
                id,
                provider,
                provider_environment,
                mpesa_receipt_number,
                COALESCE(verified_at, created_at)
            FROM payments
            WHERE mpesa_receipt_number IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    """Protect worker receipt history before dropping the shared registry."""
    bind = op.get_bind()

    worker_receipts = bind.execute(
        sa.text(
            """
            SELECT count(*)
            FROM payment_receipt_registry
            WHERE workflow = 'worker'
            """
        )
    ).scalar_one()

    if worker_receipts:
        raise RuntimeError("Cannot downgrade: worker payment receipt history exists.")

    op.drop_table("payment_receipt_registry")
