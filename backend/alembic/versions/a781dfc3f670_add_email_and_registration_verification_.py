"""Add email and registration verification challenges.

Revision ID: a781dfc3f670
Revises: 9d2e6a4b1c80
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a781dfc3f670"
down_revision: str | Sequence[str] | None = "9d2e6a4b1c80"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add email identity fields and generalize verification challenges."""

    # Optional email identity and registration verification preferences.
    op.add_column(
        "users",
        sa.Column("email", sa.String(length=254), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_verified_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "registration_verification_channel",
            sa.String(length=20),
            nullable=True,
        ),
    )

    op.create_check_constraint(
        "ck_users_registration_verification_channel",
        "users",
        "registration_verification_channel IS NULL "
        "OR registration_verification_channel IN ('whatsapp', 'email')",
    )

    op.create_index(
        "uq_users_email",
        "users",
        [sa.text("lower(email)")],
        unique=True,
        postgresql_where=sa.text("email IS NOT NULL"),
    )

    # Preserve all existing verification records. Their original channel
    # cannot be reliably inferred, so historical rows are explicitly legacy.
    op.rename_table("phone_verifications", "verification_challenges")

    op.alter_column(
        "verification_challenges",
        "phone_number",
        new_column_name="destination",
        existing_type=sa.String(length=16),
        existing_nullable=False,
        type_=sa.String(length=254),
    )

    op.add_column(
        "verification_challenges",
        sa.Column(
            "channel",
            sa.String(length=20),
            server_default=sa.text("'legacy'"),
            nullable=False,
        ),
    )

    # New records must explicitly specify their verification channel.
    op.alter_column(
        "verification_challenges",
        "channel",
        existing_type=sa.String(length=20),
        existing_nullable=False,
        server_default=None,
    )

    op.alter_column(
        "verification_challenges",
        "purpose",
        existing_type=sa.String(length=20),
        type_=sa.String(length=30),
        existing_nullable=False,
    )

    op.drop_constraint(
        "ck_phone_verifications_purpose",
        "verification_challenges",
        type_="check",
    )
    op.create_check_constraint(
        "ck_verification_challenges_purpose",
        "verification_challenges",
        "purpose IN ('registration', 'phone_change', 'email_change')",
    )

    op.drop_constraint(
        "ck_phone_verifications_attempts",
        "verification_challenges",
        type_="check",
    )
    op.create_check_constraint(
        "ck_verification_challenges_attempts",
        "verification_challenges",
        "attempts >= 0",
    )

    op.create_check_constraint(
        "ck_verification_challenges_channel",
        "verification_challenges",
        "channel IN ('whatsapp', 'email', 'legacy')",
    )

    op.drop_index(
        "ix_phone_verifications_user_created",
        table_name="verification_challenges",
    )
    op.create_index(
        "ix_verification_challenges_user_created",
        "verification_challenges",
        ["user_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Restore the previous schema only when no information would be lost."""

    bind = op.get_bind()

    # The old users schema cannot represent email addresses or email
    # verification preferences. Refuse to discard any such information.
    user_email_data_exists = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM users
                WHERE email IS NOT NULL
                   OR email_verified_at IS NOT NULL
                   OR registration_verification_channel IS NOT NULL
            )
            """
        )
    ).scalar_one()

    if user_email_data_exists:
        raise RuntimeError("Cannot downgrade: user email or email verification data exists.")

    # The old challenge schema cannot represent email challenges,
    # email-change purposes, or destinations longer than 16 characters.
    incompatible_challenges_exist = bind.execute(
        sa.text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM verification_challenges
                WHERE channel = 'email'
                   OR purpose = 'email_change'
                   OR length(destination) > 16
            )
            """
        )
    ).scalar_one()

    if incompatible_challenges_exist:
        raise RuntimeError(
            "Cannot downgrade: verification challenges contain data "
            "that the previous schema cannot represent."
        )

    op.drop_index("uq_users_email", table_name="users")

    op.drop_constraint(
        "ck_users_registration_verification_channel",
        "users",
        type_="check",
    )

    op.drop_column("users", "registration_verification_channel")
    op.drop_column("users", "email_verified_at")
    op.drop_column("users", "email")

    op.drop_index(
        "ix_verification_challenges_user_created",
        table_name="verification_challenges",
    )

    op.drop_constraint(
        "ck_verification_challenges_channel",
        "verification_challenges",
        type_="check",
    )
    op.drop_constraint(
        "ck_verification_challenges_purpose",
        "verification_challenges",
        type_="check",
    )
    op.drop_constraint(
        "ck_verification_challenges_attempts",
        "verification_challenges",
        type_="check",
    )

    op.drop_column("verification_challenges", "channel")

    op.alter_column(
        "verification_challenges",
        "purpose",
        existing_type=sa.String(length=30),
        type_=sa.String(length=20),
        existing_nullable=False,
    )

    op.alter_column(
        "verification_challenges",
        "destination",
        new_column_name="phone_number",
        existing_type=sa.String(length=254),
        type_=sa.String(length=16),
        existing_nullable=False,
    )

    op.create_check_constraint(
        "ck_phone_verifications_purpose",
        "verification_challenges",
        "purpose IN ('registration', 'phone_change')",
    )
    op.create_check_constraint(
        "ck_phone_verifications_attempts",
        "verification_challenges",
        "attempts >= 0",
    )

    op.rename_table("verification_challenges", "phone_verifications")

    op.create_index(
        "ix_phone_verifications_user_created",
        "phone_verifications",
        ["user_id", "created_at"],
        unique=False,
    )
