"""Show or change worker subscription settings, recording every change.

Show current:
    python -m app.cli.set_worker_subscription_settings

Change:
    python -m app.cli.set_worker_subscription_settings --subscription-price 75.50

Change duration and grace:
    python -m app.cli.set_worker_subscription_settings --duration-days 60 --grace-period-days 5

Preview only:
    python -m app.cli.set_worker_subscription_settings --subscription-price 80.50 --dry-run

Exits:
    0 on success
    2 when a value is rejected, settings are missing, or a database operation fails
"""

import argparse
import sys
from decimal import Decimal, InvalidOperation

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.session import SessionLocal
from app.models.worker_subscription import WorkerSubscriptionSettings
from app.services.worker_subscription_settings import (
    WorkerSubscriptionSettingsError,
    update_worker_subscription_settings,
)


def _parse_decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("must be a valid decimal number") from exc


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Show or change worker subscription settings.")
    parser.add_argument(
        "--subscription-price",
        type=_parse_decimal,
        help="Worker subscription price in KSh.",
    )
    parser.add_argument(
        "--duration-days",
        type=int,
        help="Subscription duration in days.",
    )
    parser.add_argument(
        "--grace-period-days",
        type=int,
        help="Grace period after expiry in days.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and report proposed changes without writing them.",
    )

    return parser.parse_args(argv)


def _show(db: Session) -> bool:
    """Display current settings. Return False if they are not initialized."""
    settings = db.get(WorkerSubscriptionSettings, 1)

    if settings is None:
        print(
            "Worker subscription settings have not been initialized.",
            file=sys.stderr,
        )
        return False

    print(f"subscription_price:          {settings.subscription_price}")
    print(f"subscription_duration_days:   {settings.subscription_duration_days}")
    print(f"grace_period_days:            {settings.grace_period_days}")
    print(f"currency_code:                {settings.currency_code}")

    return True


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)

    requested = (
        args.subscription_price,
        args.duration_days,
        args.grace_period_days,
    )

    try:
        with SessionLocal() as db:
            if all(value is None for value in requested):
                return 0 if _show(db) else 2

            try:
                changes = update_worker_subscription_settings(
                    db,
                    source="cli",
                    subscription_price=args.subscription_price,
                    subscription_duration_days=args.duration_days,
                    grace_period_days=args.grace_period_days,
                )

                change_summary: list[tuple[str, Decimal, Decimal]] = [
                    (
                        change.setting_name,
                        change.old_value,
                        change.new_value,
                    )
                    for change in changes
                ]

                if args.dry_run:
                    db.rollback()
                else:
                    db.commit()

            except WorkerSubscriptionSettingsError as exc:
                db.rollback()
                print(f"Rejected: {exc}", file=sys.stderr)
                return 2

            except SQLAlchemyError:
                db.rollback()
                print(
                    "Database operation failed; no changes were committed.",
                    file=sys.stderr,
                )
                return 2

    except SQLAlchemyError:
        print(
            "Could not access the database. Check the database connection.",
            file=sys.stderr,
        )
        return 2

    if not change_summary:
        print("No changes: the requested values already match.")
        return 0

    if args.dry_run:
        prefix = "DRY RUN - nothing was written. Would change"
    else:
        prefix = "Changed"

    print(f"{prefix} {len(change_summary)} setting(s):")

    for setting_name, old_value, new_value in change_summary:
        print(f"  {setting_name}: {old_value} -> {new_value}")

    print("Existing subscription payments and granted periods retain their original snapshots.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
