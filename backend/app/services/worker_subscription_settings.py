from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import UserRole
from app.models.worker_subscription import (
    WorkerSubscriptionSettingChange,
    WorkerSubscriptionSettings,
)

PRICE_LIMITS = (Decimal("1.00"), Decimal("100000.00"))
DURATION_LIMITS = (1, 365)
GRACE_PERIOD_LIMITS = (0, 30)

INTEGER_LIMITS = {
    "subscription_duration_days": DURATION_LIMITS,
    "grace_period_days": GRACE_PERIOD_LIMITS,
}

SOURCES = {"cli", "admin"}


class WorkerSubscriptionSettingsError(Exception):
    """Base class for worker subscription settings failures."""


class WorkerSubscriptionSettingsValidationError(WorkerSubscriptionSettingsError):
    """Raised when a requested setting value is not acceptable."""


class WorkerSubscriptionSettingsNotFoundError(WorkerSubscriptionSettingsError):
    """Raised when the settings row has not been initialized."""


def _validate_price(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise WorkerSubscriptionSettingsValidationError(
            "subscription_price must be a whole or decimal monetary value."
        )

    try:
        amount = Decimal(value)

        if not amount.is_finite():
            raise WorkerSubscriptionSettingsValidationError(
                "subscription_price must be a finite monetary value."
            )

        if not PRICE_LIMITS[0] <= amount <= PRICE_LIMITS[1]:
            raise WorkerSubscriptionSettingsValidationError(
                "subscription_price must be between KSh 1 and KSh 100,000."
            )

        if amount != amount.quantize(Decimal("0.01")):
            raise WorkerSubscriptionSettingsValidationError(
                "subscription_price must have no more than two decimal places."
            )

    except InvalidOperation as exc:
        raise WorkerSubscriptionSettingsValidationError(
            "subscription_price must be a valid monetary value."
        ) from exc

    return amount


def _validate_integer(name: str, value: object) -> int:
    low, high = INTEGER_LIMITS[name]

    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise WorkerSubscriptionSettingsValidationError(
            f"{name} must be a whole number from {low} to {high}."
        )

    return value


def _validate_admin_actor(db: Session, actor_id: UUID | None) -> None:
    """Require and lock the administrator role belonging to the recorded actor."""
    if actor_id is None:
        raise WorkerSubscriptionSettingsValidationError(
            "An administrator actor is required for admin-originated changes."
        )

    admin_role_id = db.scalar(
        select(UserRole.id)
        .where(
            UserRole.user_id == actor_id,
            UserRole.role == "admin",
        )
        .with_for_update()
        .limit(1)
    )

    if admin_role_id is None:
        raise WorkerSubscriptionSettingsValidationError(
            "The recorded actor does not have the administrator role."
        )


def update_worker_subscription_settings(
    db: Session,
    *,
    source: str,
    changed_by_user_id: UUID | None = None,
    subscription_price: Decimal | int | None = None,
    subscription_duration_days: int | None = None,
    grace_period_days: int | None = None,
) -> list[WorkerSubscriptionSettingChange]:
    """Apply setting changes and record one history row per changed value.

    All requested values are validated before database writes.
    Administrator-originated changes require an existing administrator actor.

    The singleton settings row is locked to prevent concurrent updates.
    The caller is responsible for committing or rolling back the transaction.

    Existing payments and subscription periods are not modified. Their
    stored price, duration, and grace-period snapshots remain authoritative.
    """
    if source not in SOURCES:
        raise WorkerSubscriptionSettingsValidationError("Unknown change source.")

    requested = {
        name: value
        for name, value in (
            ("subscription_price", subscription_price),
            ("subscription_duration_days", subscription_duration_days),
            ("grace_period_days", grace_period_days),
        )
        if value is not None
    }

    validated: dict[str, Decimal | int] = {}

    for name, value in requested.items():
        if name == "subscription_price":
            validated[name] = _validate_price(value)
        else:
            validated[name] = _validate_integer(name, value)

    if source == "admin":
        _validate_admin_actor(db, changed_by_user_id)

    settings = db.scalar(
        select(WorkerSubscriptionSettings)
        .where(WorkerSubscriptionSettings.id == 1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if settings is None:
        raise WorkerSubscriptionSettingsNotFoundError(
            "Worker subscription settings have not been initialized."
        )

    changes: list[WorkerSubscriptionSettingChange] = []

    for name, new_value in validated.items():
        current_value = Decimal(str(getattr(settings, name)))
        new_decimal_value = Decimal(new_value)

        if current_value == new_decimal_value:
            continue

        change = WorkerSubscriptionSettingChange(
            setting_name=name,
            old_value=current_value,
            new_value=new_decimal_value,
            changed_by_user_id=changed_by_user_id,
            source=source,
        )
        db.add(change)

        setattr(
            settings,
            name,
            new_decimal_value if name == "subscription_price" else new_value,
        )
        changes.append(change)

    if changes:
        settings.updated_by_user_id = changed_by_user_id if source == "admin" else None

    db.flush()
    return changes
