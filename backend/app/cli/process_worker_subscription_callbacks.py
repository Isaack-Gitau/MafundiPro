"""Process durable worker subscription payment callback inbox entries.

Run once: python -m app.cli.process_worker_subscription_callbacks
Limit work: python -m app.cli.process_worker_subscription_callbacks --limit 50

Expired processing leases are returned to the retry queue. Callback processing
is safe to retry because payment verification and subscription granting are
idempotent.
"""

import argparse
import sys
from datetime import timedelta

from app.api.dependencies.payments import get_payment_provider
from app.core.errors import AppError
from app.database.session import SessionLocal
from app.services.worker_subscription_callbacks import (
    claim_next_worker_subscription_callback,
    process_claimed_worker_subscription_callback,
    recover_expired_worker_subscription_callback_claims,
)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Process durable worker subscription payment callbacks."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum number of callbacks to process per run (1-1000).",
    )
    parser.add_argument(
        "--lease-minutes",
        type=int,
        default=5,
        help="Processing lease duration before an abandoned claim is recovered.",
    )
    args = parser.parse_args(argv)

    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000.")
    if args.lease_minutes < 1:
        parser.error("--lease-minutes must be at least 1.")

    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    lease_duration = timedelta(minutes=args.lease_minutes)

    try:
        with SessionLocal() as db:
            recovered = recover_expired_worker_subscription_callback_claims(
                db,
                lease_duration=lease_duration,
                batch_size=args.limit,
            )
            db.commit()
    except Exception as exc:
        print(
            f"Could not recover expired worker subscription callback claims: {type(exc).__name__}"
        )
        return 1

    try:
        provider = get_payment_provider()
    except AppError:
        print(
            "Expired worker callback claims were recovered, "
            "but the payment provider is unavailable."
        )
        return 2

    processed = 0
    retryable = 0
    stale = 0
    failed = 0
    needs_review = 0
    errors = 0

    for _ in range(args.limit):
        try:
            with SessionLocal() as db:
                claim = claim_next_worker_subscription_callback(db, provider)
                # Persist the processing lease before callback processing.
                db.commit()
        except Exception as exc:
            print(f"Could not claim a worker subscription callback: {type(exc).__name__}")
            errors += 1
            break

        if claim is None:
            break

        inbox_id, claimed_at = claim

        try:
            with SessionLocal() as db:
                outcome = process_claimed_worker_subscription_callback(
                    db,
                    provider,
                    inbox_id,
                    claimed_at,
                )
                db.commit()
        except Exception as exc:
            # The committed claim remains recoverable after its lease expires.
            errors += 1
            print(
                "Worker subscription callback processing failed for "
                f"{inbox_id}: {type(exc).__name__}"
            )
            continue

        if outcome in {"unknown_payment", "verification_unavailable"}:
            retryable += 1
        elif outcome == "stale_claim":
            stale += 1
        elif outcome == "invalid_stored_callback":
            failed += 1
        elif outcome == "needs_review":
            needs_review += 1
        elif outcome in {
            "granted",
            "duplicate",
            "payment_failed",
            "duplicate_receipt",
            "verification_failed",
            "rejected_invalid_success",
        }:
            processed += 1
        else:
            errors += 1
            print(f"Unexpected worker subscription callback outcome for {inbox_id}: {outcome}")

    print("Worker subscription callback inbox processing completed.")
    print(f"  Expired claims recovered: {recovered}")
    print(f"  Processed callbacks: {processed}")
    print(f"  Retryable callbacks: {retryable}")
    print(f"  Stale claims: {stale}")
    print(f"  Invalid stored callbacks: {failed}")
    print(f"  Payments requiring review: {needs_review}")
    print(f"  Processing errors: {errors}")

    return 1 if errors or failed or needs_review else 0


if __name__ == "__main__":
    sys.exit(main())
