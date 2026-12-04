"""extend verification rate limit scopes

Revision ID: 541949389542
Revises: e99e2ca7b852
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "541949389542"
down_revision: str | Sequence[str] | None = "e99e2ca7b852"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Allow verification-specific scopes in the shared rate-limit table."""
    op.drop_constraint(
        "ck_login_rate_limits_scope",
        "login_rate_limits",
        type_="check",
    )
    op.create_check_constraint(
        "ck_login_rate_limits_scope",
        "login_rate_limits",
        "scope IN ('username_ip', 'ip', 'verification_ip', 'challenge_ip')",
    )


def downgrade() -> None:
    """Restore the original login-only rate-limit scopes."""
    op.drop_constraint(
        "ck_login_rate_limits_scope",
        "login_rate_limits",
        type_="check",
    )
    op.create_check_constraint(
        "ck_login_rate_limits_scope",
        "login_rate_limits",
        "scope IN ('username_ip', 'ip')",
    )
