"""Dispatch queued worker subscription payments to the configured provider.

Run once: python -m app.cli.dispatch_worker_subscription_payments
Limit work: python -m app.cli.dispatch_worker_subscription_payments --limit 20

Expired claims and ambiguous provider outcomes are marked uncertain.
They are never automatically resubmitted.
"""

import argparse
import sys
from datetime import timedelta

from app.api.dependencies.payments import get_payment_provider
from app.core.errors import AppError
from app.database.session import SessionLocal
from app.services.worker_subscription_dispatch import (
    build_worker_subscription_stk_push_request,
    claim_next_worker_subscription_payment,
    mark_expired_worker_subscription_claims_uncertain,
    record_worker_subscription_submission_success,
    record_worker_subscription_submission_uncertain,
)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Dispatch queued worker subscription payments.")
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
            expired_count = mark_expired_worker_subscription_claims_uncertain(
                db,
                lease_duration=lease_duration,
                batch_size=args.limit,
            )
            db.commit()
    except Exception as exc:
        print(f"Could not recover expired worker subscription claims: {type(exc).__name__}")
        return 1

    try:
        provider = get_payment_provider()
    except AppError:
        print(
            "Expired worker subscription claims were recovered, "
            "but the payment provider is unavailable."
        )
        return 2

    submitted = 0
    uncertain = 0
    errors = 0

    for _ in range(args.limit):
        try:
            with SessionLocal() as db:
                claim = claim_next_worker_subscription_payment(db, provider)
                # Persist the processing lease before external provider I/O.
                db.commit()
        except Exception as exc:
            print(f"Could not claim a worker subscription payment: {type(exc).__name__}")
            errors += 1
            break

        if claim is None:
            break

        try:
            result = provider.initiate_stk_push(build_worker_subscription_stk_push_request(claim))
        except Exception as exc:
            try:
                with SessionLocal() as db:
                    recorded = record_worker_subscription_submission_uncertain(
                        db,
                        claim,
                        exc,
                    )
                    db.commit()

                if recorded:
                    uncertain += 1
                else:
                    errors += 1
                    print(
                        "Could not record uncertain worker subscription outcome "
                        f"for {claim.payment_id}."
                    )
            except Exception as record_exc:
                errors += 1
                print(
                    "Could not persist worker subscription provider outcome for "
                    f"{claim.payment_id}: {type(record_exc).__name__}"
                )
            continue

        try:
            with SessionLocal() as db:
                recorded = record_worker_subscription_submission_success(
                    db,
                    claim,
                    result,
                )
                db.commit()

            if recorded:
                submitted += 1
            else:
                uncertain += 1
                print(
                    "Provider accepted a worker subscription payment whose "
                    f"claim or payment state changed: {claim.payment_id}"
                )
        except Exception as exc:
            # The provider may already have accepted the request. Never retry it.
            # Try to persist an uncertain state; otherwise lease recovery handles it.
            try:
                with SessionLocal() as db:
                    record_worker_subscription_submission_uncertain(
                        db,
                        claim,
                        exc,
                    )
                    db.commit()
            except Exception as record_exc:
                print(
                    "Could not persist uncertain worker subscription outcome for "
                    f"{claim.payment_id}: {type(record_exc).__name__}"
                )

            uncertain += 1
            print(
                f"Could not confirm worker subscription submission for "
                f"{claim.payment_id}: {type(exc).__name__}"
            )

    print("Worker subscription payment dispatch completed.")
    print(f"  Expired claims marked uncertain: {expired_count}")
    print(f"  Provider submissions accepted: {submitted}")
    print(f"  Uncertain outcomes: {uncertain}")
    print(f"  Processing errors: {errors}")

    return 1 if uncertain or errors or expired_count else 0


if __name__ == "__main__":
    sys.exit(main())
