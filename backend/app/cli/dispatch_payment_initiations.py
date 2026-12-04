"""Dispatch queued payment initiations to the configured provider.

Run once: python -m app.cli.dispatch_payment_initiations
Limit work: python -m app.cli.dispatch_payment_initiations --limit 20

Expired claims and ambiguous provider outcomes are marked uncertain.
They are never automatically resubmitted.
"""

import argparse
import sys
from datetime import timedelta

from app.api.dependencies.payments import get_payment_provider
from app.core.errors import AppError
from app.database.session import SessionLocal
from app.services.payment_dispatch import (
    build_stk_push_request,
    claim_next_payment,
    mark_expired_claims_uncertain,
    record_submission_success,
    record_submission_uncertain,
)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Dispatch queued payment initiations.")
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum number of payment submissions per run (1-500).",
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


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)

    lease_duration = timedelta(minutes=args.lease_minutes)

    try:
        with SessionLocal() as db:
            expired_count = mark_expired_claims_uncertain(
                db,
                lease_duration=lease_duration,
                batch_size=args.limit,
            )
            db.commit()
    except Exception as exc:
        print(f"Could not recover expired claims: {type(exc).__name__}")
        return 1

    try:
        provider = get_payment_provider()
    except AppError:
        print("Expired claims were recovered, but the payment provider is unavailable.")
        return 2

    submitted = 0
    uncertain = 0
    errors = 0

    for _ in range(args.limit):
        try:
            with SessionLocal() as db:
                claim = claim_next_payment(db, provider)
                # Commit before contacting the provider. This releases row locks
                # and makes the processing lease durable before external I/O.
                db.commit()
        except Exception as exc:
            print(f"Could not claim a payment: {type(exc).__name__}")
            errors += 1
            break

        if claim is None:
            break

        try:
            result = provider.initiate_stk_push(build_stk_push_request(claim))
        except Exception as exc:
            try:
                with SessionLocal() as db:
                    recorded = record_submission_uncertain(db, claim, exc)
                    db.commit()
                if recorded:
                    uncertain += 1
                else:
                    errors += 1
                    print(f"Could not record uncertain outcome for {claim.payment_id}.")
            except Exception as record_exc:
                errors += 1
                print(
                    "Could not persist provider outcome for "
                    f"{claim.payment_id}: {type(record_exc).__name__}"
                )
            continue

        try:
            with SessionLocal() as db:
                recorded = record_submission_success(db, claim, result)
                db.commit()

            if recorded:
                submitted += 1
            else:
                uncertain += 1
                print(
                    "Provider accepted a payment whose claim or payment state "
                    f"changed: {claim.payment_id}"
                )
        except Exception as exc:
            # The provider may already have accepted the request. Never retry it.
            # Try to persist an uncertain state; if persistence is unavailable,
            # the processing lease will eventually be recovered as uncertain.
            try:
                with SessionLocal() as db:
                    record_submission_uncertain(db, claim, exc)
                    db.commit()
            except Exception as record_exc:
                print(
                    "Could not persist uncertain outcome for "
                    f"{claim.payment_id}: {type(record_exc).__name__}"
                )

            uncertain += 1
            print(f"Could not confirm submission for {claim.payment_id}: {type(exc).__name__}")

    print("Payment initiation dispatch completed.")
    print(f"  Expired claims marked uncertain: {expired_count}")
    print(f"  Provider submissions accepted: {submitted}")
    print(f"  Uncertain outcomes: {uncertain}")
    print(f"  Processing errors: {errors}")

    return 1 if uncertain or errors or expired_count else 0


if __name__ == "__main__":
    sys.exit(main())
