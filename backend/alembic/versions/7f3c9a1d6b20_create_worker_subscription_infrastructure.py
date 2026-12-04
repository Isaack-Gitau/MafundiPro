"""Create independent worker subscription and payment infrastructure.

Revision ID: 7f3c9a1d6b20
Revises: c4f8a1d29e63
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "7f3c9a1d6b20"
down_revision: str | Sequence[str] | None = "c4f8a1d29e63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create worker subscription settings, entitlements, and payment queues."""
    op.create_table(
        "worker_subscription_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "subscription_price",
            sa.Numeric(precision=12, scale=2),
            server_default=sa.text("50.00"),
            nullable=False,
        ),
        sa.Column(
            "subscription_duration_days",
            sa.Integer(),
            server_default=sa.text("30"),
            nullable=False,
        ),
        sa.Column(
            "grace_period_days",
            sa.Integer(),
            server_default=sa.text("2"),
            nullable=False,
        ),
        sa.Column(
            "currency_code",
            sa.String(length=3),
            server_default=sa.text("'KES'"),
            nullable=False,
        ),
        sa.Column("updated_by_user_id", sa.Uuid(), nullable=True),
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
            "id = 1",
            name="ck_worker_subscription_settings_singleton",
        ),
        sa.CheckConstraint(
            "subscription_price BETWEEN 1.00 AND 100000.00",
            name="ck_worker_subscription_settings_price",
        ),
        sa.CheckConstraint(
            "subscription_duration_days BETWEEN 1 AND 365",
            name="ck_worker_subscription_settings_duration",
        ),
        sa.CheckConstraint(
            "grace_period_days BETWEEN 0 AND 30",
            name="ck_worker_subscription_settings_grace",
        ),
        sa.CheckConstraint(
            "length(currency_code) = 3",
            name="ck_worker_subscription_settings_currency",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_user_id"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.execute(
        sa.text(
            """
            INSERT INTO worker_subscription_settings (
                id,
                subscription_price,
                subscription_duration_days,
                grace_period_days,
                currency_code
            )
            VALUES (1, 50.00, 30, 2, 'KES')
            """
        )
    )

    op.create_table(
        "worker_subscription_setting_changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("setting_name", sa.String(length=40), nullable=False),
        sa.Column("old_value", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("new_value", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("changed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "setting_name IN "
            "('subscription_price', 'subscription_duration_days', 'grace_period_days')",
            name="ck_worker_subscription_setting_changes_name",
        ),
        sa.CheckConstraint(
            "source IN ('cli', 'admin')",
            name="ck_worker_subscription_setting_changes_source",
        ),
        sa.CheckConstraint(
            "source != 'admin' OR changed_by_user_id IS NOT NULL",
            name="ck_worker_subscription_setting_changes_admin_actor",
        ),
        sa.CheckConstraint(
            sa.or_(
                sa.and_(
                    sa.column("setting_name") == sa.literal_column("'subscription_price'"),
                    sa.column("old_value") >= sa.literal_column("1.00"),
                    sa.column("old_value") <= sa.literal_column("100000.00"),
                    sa.column("new_value") >= sa.literal_column("1.00"),
                    sa.column("new_value") <= sa.literal_column("100000.00"),
                ),
                sa.and_(
                    sa.column("setting_name") == sa.literal_column("'subscription_duration_days'"),
                    sa.and_(
                        sa.column("old_value") >= sa.literal_column("1"),
                        sa.column("old_value") <= sa.literal_column("365"),
                        sa.column("old_value") == sa.func.trunc(sa.column("old_value")),
                    ),
                    sa.and_(
                        sa.column("new_value") >= sa.literal_column("1"),
                        sa.column("new_value") <= sa.literal_column("365"),
                        sa.column("new_value") == sa.func.trunc(sa.column("new_value")),
                    ),
                ),
                sa.and_(
                    sa.column("setting_name") == sa.literal_column("'grace_period_days'"),
                    sa.and_(
                        sa.column("old_value") >= sa.literal_column("0"),
                        sa.column("old_value") <= sa.literal_column("30"),
                        sa.column("old_value") == sa.func.trunc(sa.column("old_value")),
                    ),
                    sa.and_(
                        sa.column("new_value") >= sa.literal_column("0"),
                        sa.column("new_value") <= sa.literal_column("30"),
                        sa.column("new_value") == sa.func.trunc(sa.column("new_value")),
                    ),
                ),
            ),
            name="ck_worker_subscription_setting_changes_values",
        ),
        sa.ForeignKeyConstraint(
            ["changed_by_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_worker_subscription_setting_changes_created",
        "worker_subscription_setting_changes",
        ["created_at"],
        unique=False,
    )

    op.create_table(
        "worker_subscriptions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("paid_through_at", sa.DateTime(timezone=True), nullable=True),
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
            "paid_through_at IS NULL OR paid_through_at >= created_at",
            name="ck_worker_subscriptions_paid_through",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_worker_subscriptions_user_id"),
        sa.UniqueConstraint(
            "id",
            "user_id",
            name="uq_worker_subscriptions_id_user_id",
        ),
    )
    op.create_index(
        "ix_worker_subscriptions_paid_through",
        "worker_subscriptions",
        ["paid_through_at"],
        unique=False,
    )

    op.create_table(
        "worker_subscription_payments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column(
            "provider_environment",
            sa.String(length=12),
            server_default=sa.text("'sandbox'"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("provider_reference", sa.String(length=160), nullable=True),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False),
        sa.Column("subscription_duration_days", sa.Integer(), nullable=False),
        sa.Column("grace_period_days", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("payer_phone", sa.String(length=16), nullable=False),
        sa.Column(
            "provider_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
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
            "status IN ('pending', 'succeeded', 'failed', 'cancelled')",
            name="ck_worker_subscription_payments_status",
        ),
        sa.CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_worker_subscription_payments_environment",
        ),
        sa.CheckConstraint(
            "amount BETWEEN 1.00 AND 100000.00",
            name="ck_worker_subscription_payments_amount",
        ),
        sa.CheckConstraint(
            "length(currency_code) = 3",
            name="ck_worker_subscription_payments_currency",
        ),
        sa.CheckConstraint(
            "subscription_duration_days BETWEEN 1 AND 365",
            name="ck_worker_subscription_payments_duration",
        ),
        sa.CheckConstraint(
            "grace_period_days BETWEEN 0 AND 30",
            name="ck_worker_subscription_payments_grace",
        ),
        sa.CheckConstraint(
            "status <> 'succeeded' OR verified_at IS NOT NULL",
            name="ck_worker_subscription_payments_success_requires_verification",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
        sa.UniqueConstraint(
            "id",
            "user_id",
            name="uq_worker_subscription_payments_id_user_id",
        ),
    )
    op.create_index(
        "uq_worker_subscription_payments_provider_reference",
        "worker_subscription_payments",
        ["provider", "provider_environment", "provider_reference"],
        unique=True,
        postgresql_where=sa.text("provider_reference IS NOT NULL"),
    )
    op.create_index(
        "uq_worker_subscription_payments_one_pending_per_user",
        "worker_subscription_payments",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_worker_subscription_payments_user_created",
        "worker_subscription_payments",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "worker_subscription_periods",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subscription_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("grace_period_days", sa.Integer(), nullable=False),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "ends_at > starts_at",
            name="ck_worker_subscription_periods_date_order",
        ),
        sa.CheckConstraint(
            "grace_period_days BETWEEN 0 AND 30",
            name="ck_worker_subscription_periods_grace",
        ),
        sa.ForeignKeyConstraint(
            ["subscription_id", "user_id"],
            ["worker_subscriptions.id", "worker_subscriptions.user_id"],
            ondelete="RESTRICT",
            name="fk_worker_subscription_periods_subscription_user",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id", "user_id"],
            [
                "worker_subscription_payments.id",
                "worker_subscription_payments.user_id",
            ],
            ondelete="RESTRICT",
            name="fk_worker_subscription_periods_payment_user",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "payment_id",
            name="uq_worker_subscription_periods_payment_id",
        ),
    )
    op.create_index(
        "ix_worker_subscription_periods_subscription_start",
        "worker_subscription_periods",
        ["subscription_id", "starts_at"],
        unique=False,
    )

    op.execute(
        """
        CREATE FUNCTION prevent_worker_subscription_period_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION
                'Worker subscription periods are immutable; % is prohibited.',
                TG_OP;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_worker_subscription_periods_immutable
        BEFORE UPDATE OR DELETE ON worker_subscription_periods
        FOR EACH ROW
        EXECUTE FUNCTION prevent_worker_subscription_period_mutation()
        """
    )

    op.create_table(
        "worker_subscription_payment_outbox",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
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
            name="ck_worker_subscription_payment_outbox_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_worker_subscription_payment_outbox_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_worker_subscription_payment_outbox_claim",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["worker_subscription_payments.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("payment_id"),
    )
    op.create_index(
        "ix_worker_subscription_payment_outbox_dispatch",
        "worker_subscription_payment_outbox",
        ["status", "available_at"],
        unique=False,
    )

    op.create_table(
        "worker_subscription_callback_inbox",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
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
            name="ck_worker_subscription_callback_inbox_status",
        ),
        sa.CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_worker_subscription_callback_inbox_environment",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_worker_subscription_callback_inbox_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_worker_subscription_callback_inbox_claim",
        ),
        sa.CheckConstraint(
            "(status = 'processed') = (processed_at IS NOT NULL)",
            name="ck_worker_subscription_callback_inbox_processed_at",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["worker_subscription_payments.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_worker_subscription_callback_inbox_dispatch",
        "worker_subscription_callback_inbox",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "uq_worker_subscription_callback_inbox_provider_reference",
        "worker_subscription_callback_inbox",
        ["provider", "provider_environment", "provider_reference"],
        unique=True,
    )

    op.create_table(
        "worker_subscription_payment_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column("event_type", sa.String(length=20), nullable=False),
        sa.Column("outcome", sa.String(length=40), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('callback', 'status_query')",
            name="ck_worker_subscription_payment_events_type",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["worker_subscription_payments.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_worker_subscription_payment_events_payment_created",
        "worker_subscription_payment_events",
        ["payment_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "payment_callback_ingress",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column(
            "provider_environment",
            sa.String(length=20),
            nullable=False,
        ),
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
        sa.Column("target_workflow", sa.String(length=20), nullable=True),
        sa.Column("target_payment_id", sa.Uuid(), nullable=True),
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
        sa.Column("routed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.CheckConstraint(
            "status IN ('received', 'processing', 'unmatched', 'routed', 'failed')",
            name="ck_payment_callback_ingress_status",
        ),
        sa.CheckConstraint(
            "provider_environment IN ('sandbox', 'production')",
            name="ck_payment_callback_ingress_environment",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_payment_callback_ingress_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing') = (claimed_at IS NOT NULL)",
            name="ck_payment_callback_ingress_claim",
        ),
        sa.CheckConstraint(
            "(status = 'routed') = (routed_at IS NOT NULL)",
            name="ck_payment_callback_ingress_routed_at",
        ),
        sa.CheckConstraint(
            "(target_workflow IS NULL) = (target_payment_id IS NULL)",
            name="ck_payment_callback_ingress_target_pair",
        ),
        sa.CheckConstraint(
            "target_workflow IS NULL OR target_workflow IN ('employer', 'worker')",
            name="ck_payment_callback_ingress_target_workflow",
        ),
        sa.CheckConstraint(
            "(status = 'routed') = (target_payment_id IS NOT NULL)",
            name="ck_payment_callback_ingress_routed_target",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_payment_callback_ingress_dispatch",
        "payment_callback_ingress",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "uq_payment_callback_ingress_provider_reference",
        "payment_callback_ingress",
        ["provider", "provider_environment", "provider_reference"],
        unique=True,
    )


def downgrade() -> None:
    """Refuse to discard worker subscription or payment history."""
    bind = op.get_bind()

    protected_tables = (
        "payment_callback_ingress",
        "worker_subscription_payment_events",
        "worker_subscription_callback_inbox",
        "worker_subscription_payment_outbox",
        "worker_subscription_periods",
        "worker_subscription_payments",
        "worker_subscriptions",
        "worker_subscription_setting_changes",
    )

    for table_name in protected_tables:
        row_count = bind.execute(sa.text(f'SELECT count(*) FROM "{table_name}"')).scalar_one()
        if row_count:
            raise RuntimeError(f"Cannot downgrade: {table_name} contains historical records.")

    op.drop_index(
        "uq_payment_callback_ingress_provider_reference",
        table_name="payment_callback_ingress",
    )
    op.drop_index(
        "ix_payment_callback_ingress_dispatch",
        table_name="payment_callback_ingress",
    )
    op.drop_table("payment_callback_ingress")

    op.drop_index(
        "ix_worker_subscription_payment_events_payment_created",
        table_name="worker_subscription_payment_events",
    )
    op.drop_table("worker_subscription_payment_events")

    op.drop_index(
        "uq_worker_subscription_callback_inbox_provider_reference",
        table_name="worker_subscription_callback_inbox",
    )
    op.drop_index(
        "ix_worker_subscription_callback_inbox_dispatch",
        table_name="worker_subscription_callback_inbox",
    )
    op.drop_table("worker_subscription_callback_inbox")

    op.drop_index(
        "ix_worker_subscription_payment_outbox_dispatch",
        table_name="worker_subscription_payment_outbox",
    )
    op.drop_table("worker_subscription_payment_outbox")

    op.execute(
        """
        DROP TRIGGER trg_worker_subscription_periods_immutable
        ON worker_subscription_periods
        """
    )
    op.execute("DROP FUNCTION prevent_worker_subscription_period_mutation()")

    op.drop_index(
        "ix_worker_subscription_periods_subscription_start",
        table_name="worker_subscription_periods",
    )
    op.drop_table("worker_subscription_periods")

    op.drop_index(
        "ix_worker_subscription_payments_user_created",
        table_name="worker_subscription_payments",
    )
    op.drop_index(
        "uq_worker_subscription_payments_one_pending_per_user",
        table_name="worker_subscription_payments",
    )
    op.drop_index(
        "uq_worker_subscription_payments_provider_reference",
        table_name="worker_subscription_payments",
    )
    op.drop_table("worker_subscription_payments")

    op.drop_index(
        "ix_worker_subscriptions_paid_through",
        table_name="worker_subscriptions",
    )
    op.drop_table("worker_subscriptions")

    op.drop_index(
        "ix_worker_subscription_setting_changes_created",
        table_name="worker_subscription_setting_changes",
    )
    op.drop_table("worker_subscription_setting_changes")

    op.drop_table("worker_subscription_settings")
