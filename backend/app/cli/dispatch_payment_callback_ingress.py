"""Dispatch durable provider callbacks to their payment workflows.

Run once: python -m app.cli.dispatch_payment_callback_ingress
Limit work: python -m app.cli.dispatch_payment_callback_ingress --limit 50

This dispatcher performs database-only routing. It never queries the payment
provider or grants credits/subscriptions.
"""

import argparse
import sys
from datetime import timedelta

from app.database.session import SessionLocal
from app.services.payment_callback_ingress import (
    claim_next_payment_callback,
    recover_expired_payment_callback_claims,
    route_claimed_payment_callback,
)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Route durable payment callback ingress records.")
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum number of callbacks to route per run (1-1000).",
    )
    parser.add_argument(
        "--lease-minutes",
        type=int,
        default=5,
        help="Routing lease duration before an abandoned claim is recovered.",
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
            recovered = recover_expired_payment_callback_claims(
                db,
                lease_duration=lease_duration,
                batch_size=args.limit,
            )
            db.commit()
    except Exception as exc:
        print(f"Could not recover expired ingress claims: {type(exc).__name__}")
        return 1

    routed = 0
    unmatched = 0
    stale = 0
    failed = 0
    errors = 0

    for _ in range(args.limit):
        try:
            with SessionLocal() as db:
                claim = claim_next_payment_callback(db)
                # Persist the lease before attempting routing in another session.
                db.commit()
        except Exception as exc:
            print(f"Could not claim a callback ingress record: {type(exc).__name__}")
            errors += 1
            break

        if claim is None:
            break

        ingress_id, claimed_at = claim

        try:
            with SessionLocal() as db:
                outcome = route_claimed_payment_callback(
                    db,
                    ingress_id,
                    claimed_at,
                )
                db.commit()
        except Exception as exc:
            # The committed claim remains recoverable when its lease expires.
            errors += 1
            print(f"Callback ingress routing failed for {ingress_id}: {type(exc).__name__}")
            continue

        if outcome == "routed":
            routed += 1
        elif outcome == "unmatched":
            unmatched += 1
        elif outcome == "stale_claim":
            stale += 1
        elif outcome == "failed":
            failed += 1
        else:
            errors += 1
            print(f"Unexpected routing outcome for {ingress_id}: {outcome}")

    print("Payment callback ingress dispatch completed.")
    print(f"  Expired claims recovered: {recovered}")
    print(f"  Routed callbacks: {routed}")
    print(f"  Unmatched callbacks queued for retry: {unmatched}")
    print(f"  Stale claims: {stale}")
    print(f"  Failed callbacks requiring review: {failed}")
    print(f"  Dispatch errors: {errors}")

    return 1 if failed or errors else 0


if __name__ == "__main__":
    sys.exit(main())
