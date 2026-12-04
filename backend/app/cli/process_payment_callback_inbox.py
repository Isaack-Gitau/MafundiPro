"""Process durable M-Pesa callback inbox entries.

Run once: python -m app.cli.process_payment_callback_inbox
Limit work: python -m app.cli.process_payment_callback_inbox --limit 50

Expired processing leases are returned to the retry queue. Callback processing
is safe to retry because payment verification and credit granting are idempotent.
"""

import argparse
import sys
from datetime import timedelta

from app.api.dependencies.payments import get_payment_provider
from app.core.errors import AppError
from app.database.session import SessionLocal
from app.services.payment_callbacks import (
    claim_next_callback_inbox_entry,
    process_claimed_callback_inbox_entry,
    recover_expired_callback_claims,
)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Process durable payment callback inbox entries.")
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
            recovered = recover_expired_callback_claims(
                db,
                lease_duration=lease_duration,
                batch_size=args.limit,
            )
            db.commit()
    except Exception as exc:
        print(f"Could not recover expired callback claims: {type(exc).__name__}")
        return 1

    try:
        provider = get_payment_provider()
    except AppError:
        print("Expired claims were recovered, but the payment provider is unavailable.")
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
                claim = claim_next_callback_inbox_entry(db, provider)
                # Persist the lease and release database locks before provider I/O.
                db.commit()
        except Exception as exc:
            print(f"Could not claim a callback: {type(exc).__name__}")
            errors += 1
            break

        if claim is None:
            break

        inbox_id, claimed_at = claim

        try:
            with SessionLocal() as db:
                outcome = process_claimed_callback_inbox_entry(
                    db,
                    provider,
                    inbox_id,
                    claimed_at,
                )
                db.commit()
        except Exception as exc:
            # The committed claim remains recoverable after its lease expires.
            errors += 1
            print(f"Callback processing failed for {inbox_id}: {type(exc).__name__}")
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
            # Unexpected outcomes should be visible rather than silently counted
            # as successful processing.
            errors += 1
            print(f"Unexpected callback outcome for {inbox_id}: {outcome}")

    print("Payment callback inbox processing completed.")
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
