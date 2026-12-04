"""Reconcile payment provider-environment schema across databases.

Revision ID: 9d2e6a4b1c80
Revises: 7f3c9a1d6b20
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "9d2e6a4b1c80"
down_revision: str | Sequence[str] | None = "7f3c9a1d6b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _normalize_sql(value: object) -> str:
    """Normalize simple SQL expressions for structural comparisons."""
    return "".join(str(value).lower().split()).strip("()")


def _normalize_check(value: object) -> str:
    """Normalize PostgreSQL's equivalent CHECK constraint representations."""
    expression = str(value).lower()
    expression = re.sub(
        r"::(?:character varying|text(?:\[\])?)",
        "",
        expression,
    )
    expression = re.sub(r"\bcheck\b", "", expression)
    expression = re.sub(r"\barray\s*\[", "(", expression)
    expression = expression.replace("]", ")")
    expression = re.sub(r"=\s*any\s*", " in ", expression)
    return re.sub(r"[\s()]+", "", expression)


def _index_matches(
    bind: sa.engine.Connection,
    table_name: str,
    index_name: str,
    columns: list[str],
    *,
    unique: bool,
    where: str | None = None,
) -> bool:
    """Return whether a named PostgreSQL index has the expected definition."""
    indexes = sa.inspect(bind).get_indexes(table_name)
    index = next(
        (item for item in indexes if item["name"] == index_name),
        None,
    )

    if index is None:
        return False

    if index["column_names"] != columns or index["unique"] is not unique:
        return False

    actual_where = index.get("dialect_options", {}).get("postgresql_where")

    if where is None:
        return actual_where is None

    return actual_where is not None and _normalize_sql(actual_where) == _normalize_sql(where)


def _ensure_index(
    bind: sa.engine.Connection,
    table_name: str,
    index_name: str,
    columns: list[str],
    *,
    unique: bool,
    where: str | None = None,
) -> None:
    """Create or replace an index only when its definition is incorrect."""
    if _index_matches(
        bind,
        table_name,
        index_name,
        columns,
        unique=unique,
        where=where,
    ):
        return

    existing_names = {index["name"] for index in sa.inspect(bind).get_indexes(table_name)}

    if index_name in existing_names:
        op.drop_index(index_name, table_name=table_name)

    op.create_index(
        index_name,
        table_name,
        columns,
        unique=unique,
        postgresql_where=sa.text(where) if where is not None else None,
    )


def upgrade() -> None:
    """Reconcile callback and payment indexes with provider environments."""
    bind = op.get_bind()

    callback_columns = {
        column["name"]: column for column in sa.inspect(bind).get_columns("payment_callback_inbox")
    }

    if "provider_environment" not in callback_columns:
        callback_count = bind.execute(
            sa.text("SELECT count(*) FROM payment_callback_inbox")
        ).scalar_one()

        if callback_count:
            raise RuntimeError(
                "Cannot add payment callback provider_environment: "
                "existing callback records require explicit environment "
                "attribution."
            )

        op.add_column(
            "payment_callback_inbox",
            sa.Column(
                "provider_environment",
                sa.String(length=20),
                nullable=False,
            ),
        )
    else:
        environment_column = callback_columns["provider_environment"]

        if (
            getattr(environment_column["type"], "length", None) != 20
            or environment_column["nullable"]
        ):
            raise RuntimeError(
                "Unexpected payment_callback_inbox.provider_environment "
                "definition; refusing an automatic schema conversion."
            )

    expected_check = "provider_environment IN ('sandbox', 'production')"
    check_constraints = {
        constraint["name"]: constraint
        for constraint in sa.inspect(bind).get_check_constraints("payment_callback_inbox")
    }

    existing_check = check_constraints.get("ck_payment_callback_inbox_environment")

    if existing_check is None:
        op.create_check_constraint(
            "ck_payment_callback_inbox_environment",
            "payment_callback_inbox",
            expected_check,
        )
    elif _normalize_check(existing_check["sqltext"]) != _normalize_check(expected_check):
        raise RuntimeError(
            "Unexpected definition for "
            "ck_payment_callback_inbox_environment; "
            "refusing an automatic constraint replacement."
        )

    _ensure_index(
        bind,
        "payment_callback_inbox",
        "ix_payment_callback_inbox_provider_reference",
        ["provider", "provider_environment", "provider_reference"],
        unique=False,
    )

    _ensure_index(
        bind,
        "payments",
        "uq_payments_provider_reference",
        ["provider", "provider_environment", "provider_reference"],
        unique=True,
        where="provider_reference IS NOT NULL",
    )


def downgrade() -> None:
    """Restore legacy indexes only when doing so cannot lose attribution."""
    bind = op.get_bind()

    callback_count = bind.execute(
        sa.text("SELECT count(*) FROM payment_callback_inbox")
    ).scalar_one()

    if callback_count:
        raise RuntimeError(
            "Cannot downgrade: payment callback records would lose "
            "their provider-environment attribution."
        )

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

    if duplicate_reference is not None:
        raise RuntimeError(
            "Cannot downgrade: payment provider references would collide "
            "after removing provider_environment from the unique index."
        )

    for table_name, index_name in (
        (
            "payment_callback_inbox",
            "ix_payment_callback_inbox_provider_reference",
        ),
        ("payments", "uq_payments_provider_reference"),
    ):
        existing_names = {index["name"] for index in sa.inspect(bind).get_indexes(table_name)}

        if index_name in existing_names:
            op.drop_index(index_name, table_name=table_name)

    check_constraints = {
        constraint["name"]
        for constraint in sa.inspect(bind).get_check_constraints("payment_callback_inbox")
    }

    if "ck_payment_callback_inbox_environment" in check_constraints:
        op.drop_constraint(
            "ck_payment_callback_inbox_environment",
            "payment_callback_inbox",
            type_="check",
        )

    callback_columns = {
        column["name"] for column in sa.inspect(bind).get_columns("payment_callback_inbox")
    }

    if "provider_environment" in callback_columns:
        op.drop_column(
            "payment_callback_inbox",
            "provider_environment",
        )

    op.create_index(
        "ix_payment_callback_inbox_provider_reference",
        "payment_callback_inbox",
        ["provider", "provider_reference"],
        unique=False,
    )

    op.create_index(
        "uq_payments_provider_reference",
        "payments",
        ["provider", "provider_reference"],
        unique=True,
        postgresql_where=sa.text("provider_reference IS NOT NULL"),
    )
