"""Dispatch queued registration verification messages.

Run once: python -m app.cli.dispatch_verification_deliveries
Limit work: python -m app.cli.dispatch_verification_deliveries --limit 20

Expired claims and ambiguous provider outcomes are marked uncertain.
They are never automatically resubmitted.
"""

import argparse
import sys
from collections.abc import Callable
from datetime import timedelta

from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.session import SessionLocal
from app.services.verification_delivery import (
    mark_expired_verification_delivery_claims_uncertain,
)
from app.services.verification_delivery_providers import VerificationDeliveryProvider
from app.services.verification_dispatch import dispatch_one_verification_delivery


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dispatch queued registration verification messages."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum number of messages to dispatch per run (1-500).",
    )
    parser.add_argument(
        "--lease-minutes",
        type=int,
        default=5,
        help="Processing lease duration before an abandoned claim becomes uncertain.",
    )
    args = parser.parse_args(argv)

    if not 1 <= args.limit <= 500:
        parser.error("--limit must be between 1 and 500.")
    if args.lease_minutes < 1:
        parser.error("--lease-minutes must be at least 1.")

    return args


def main(
    argv: list[str] | None = None,
    *,
    provider: VerificationDeliveryProvider | None = None,
    session_factory: Callable[[], Session] | None = None,
    encryption_key: bytes | None = None,
) -> int:
    args = _parse(argv)
    create_session = session_factory or SessionLocal
    lease_duration = timedelta(minutes=args.lease_minutes)

    if encryption_key is None and settings.verification_delivery_encryption_key is not None:
        encryption_key = settings.verification_delivery_encryption_key.get_secret_value().encode(
            "ascii"
        )

    try:
        with create_session() as db:
            expired_count = mark_expired_verification_delivery_claims_uncertain(
                db,
                lease_duration=lease_duration,
                batch_size=args.limit,
            )
            db.commit()
    except Exception as exc:
        print(f"Could not recover expired verification delivery claims: {type(exc).__name__}")
        return 1

    if provider is None or encryption_key is None:
        print(
            "Expired verification delivery claims were recovered, "
            "but a delivery provider or encryption key is unavailable."
        )
        print(f"  Expired claims marked uncertain: {expired_count}")
        return 2

    submitted = 0
    uncertain = 0
    failed = 0
    cancelled = 0
    errors = 0

    for _ in range(args.limit):
        try:
            outcome = dispatch_one_verification_delivery(
                session_factory=create_session,
                provider=provider,
                encryption_key=encryption_key,
            )
        except Exception as exc:
            errors += 1
            print(f"Verification delivery dispatch failed: {type(exc).__name__}")
            break

        if outcome == "empty":
            break
        if outcome == "submitted":
            submitted += 1
        elif outcome == "uncertain":
            uncertain += 1
        elif outcome == "failed":
            failed += 1
        elif outcome == "cancelled":
            cancelled += 1
        elif outcome == "provider_unavailable":
            errors += 1
            print("Verification delivery became unavailable during dispatch.")
            break
        else:
            errors += 1
            print(f"Unexpected verification delivery outcome: {outcome}")

    print("Verification delivery dispatch completed.")
    print(f"  Expired claims marked uncertain: {expired_count}")
    print(f"  Provider submissions accepted: {submitted}")
    print(f"  Uncertain outcomes: {uncertain}")
    print(f"  Definitive delivery failures: {failed}")
    print(f"  Cancelled stale deliveries: {cancelled}")
    print(f"  Processing errors: {errors}")

    return 1 if uncertain or failed or errors or expired_count else 0


if __name__ == "__main__":
    sys.exit(main())
