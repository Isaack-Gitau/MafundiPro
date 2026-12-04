"""Durably receive and route provider callbacks to payment workflows."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.job_advertisement import Payment, PaymentCallbackInbox
from app.models.payment_callback_ingress import PaymentCallbackIngress
from app.models.worker_subscription import (
    WorkerSubscriptionCallbackInbox,
    WorkerSubscriptionPayment,
)
from app.services.payment_providers import PaymentProvider, parse_stk_callback

CALLBACK_ROUTING_RETRY_DELAY = timedelta(seconds=60)


def receive_payment_callback(
    db: Session,
    provider: PaymentProvider,
    payload: dict,
) -> tuple[UUID, bool]:
    """Persist a validated, sanitized callback exactly once.

    The raw provider payload is deliberately not retained. In particular,
    payer phone metadata is never copied into the ingress record.
    """
    callback = parse_stk_callback(payload)

    callback_data = {
        "result_code": callback.result_code,
        "amount": None if callback.amount is None else str(callback.amount),
        "receipt": callback.receipt,
    }

    statement = (
        pg_insert(PaymentCallbackIngress)
        .values(
            provider=provider.name,
            provider_environment=provider.environment,
            provider_reference=callback.checkout_request_id,
            callback_data=callback_data,
            status="received",
            available_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(
            index_elements=[
                PaymentCallbackIngress.provider,
                PaymentCallbackIngress.provider_environment,
                PaymentCallbackIngress.provider_reference,
            ]
        )
        .returning(PaymentCallbackIngress.id)
    )

    inserted_id = db.scalar(statement)
    db.flush()

    if inserted_id is not None:
        return inserted_id, True

    existing = db.scalar(
        select(PaymentCallbackIngress).where(
            PaymentCallbackIngress.provider == provider.name,
            PaymentCallbackIngress.provider_environment == provider.environment,
            PaymentCallbackIngress.provider_reference == callback.checkout_request_id,
        )
    )
    if existing is None:
        raise RuntimeError("Callback ingress conflict could not be resolved.")

    return existing.id, False


def claim_next_payment_callback(
    db: Session,
) -> tuple[UUID, datetime] | None:
    """Claim one due ingress record without blocking other dispatchers."""
    now = datetime.now(UTC)

    entry = db.scalar(
        select(PaymentCallbackIngress)
        .where(
            PaymentCallbackIngress.status.in_(("received", "unmatched")),
            PaymentCallbackIngress.available_at <= now,
        )
        .order_by(
            PaymentCallbackIngress.available_at,
            PaymentCallbackIngress.received_at,
            PaymentCallbackIngress.id,
        )
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if entry is None:
        return None

    entry.status = "processing"
    entry.claimed_at = now
    entry.attempt_count += 1
    entry.last_error = None
    db.flush()

    return entry.id, now


def _mark_routing_failed(entry: PaymentCallbackIngress, reason: str) -> str:
    entry.status = "failed"
    entry.claimed_at = None
    entry.target_workflow = None
    entry.target_payment_id = None
    entry.routed_at = None
    entry.last_error = reason
    return "failed"


def _route_employer_callback(
    db: Session,
    entry: PaymentCallbackIngress,
    payment: Payment,
) -> str:
    existing_entries = list(
        db.scalars(
            select(PaymentCallbackInbox)
            .where(
                PaymentCallbackInbox.provider == entry.provider,
                PaymentCallbackInbox.provider_environment == entry.provider_environment,
                PaymentCallbackInbox.provider_reference == entry.provider_reference,
            )
            .order_by(PaymentCallbackInbox.received_at)
            .limit(2)
        )
    )

    if len(existing_entries) > 1:
        return _mark_routing_failed(
            entry,
            "Multiple employer callback inbox entries require manual review.",
        )

    if existing_entries:
        inbox = existing_entries[0]
        if inbox.payment_id not in (None, payment.id):
            return _mark_routing_failed(
                entry,
                "Existing employer callback inbox entry points to a different payment.",
            )
        if inbox.payment_id is None:
            inbox.payment_id = payment.id
            if inbox.status == "unmatched":
                inbox.status = "received"
                inbox.available_at = datetime.now(UTC)
                inbox.last_error = None
    else:
        db.add(
            PaymentCallbackInbox(
                payment_id=payment.id,
                provider=entry.provider,
                provider_environment=entry.provider_environment,
                provider_reference=entry.provider_reference,
                callback_data=entry.callback_data,
                status="received",
                available_at=datetime.now(UTC),
            )
        )

    return "routed"


def _route_worker_callback(
    db: Session,
    entry: PaymentCallbackIngress,
    payment: WorkerSubscriptionPayment,
) -> str:
    inbox = db.scalar(
        select(WorkerSubscriptionCallbackInbox).where(
            WorkerSubscriptionCallbackInbox.provider == entry.provider,
            WorkerSubscriptionCallbackInbox.provider_environment == entry.provider_environment,
            WorkerSubscriptionCallbackInbox.provider_reference == entry.provider_reference,
        )
    )

    if inbox is not None:
        if inbox.payment_id not in (None, payment.id):
            return _mark_routing_failed(
                entry,
                "Existing worker callback inbox entry points to a different payment.",
            )
        if inbox.payment_id is None:
            inbox.payment_id = payment.id
            if inbox.status == "unmatched":
                inbox.status = "received"
                inbox.available_at = datetime.now(UTC)
                inbox.claimed_at = None
                inbox.last_error = None
    else:
        db.add(
            WorkerSubscriptionCallbackInbox(
                payment_id=payment.id,
                provider=entry.provider,
                provider_environment=entry.provider_environment,
                provider_reference=entry.provider_reference,
                callback_data=entry.callback_data,
                status="received",
                available_at=datetime.now(UTC),
            )
        )

    return "routed"


def route_claimed_payment_callback(
    db: Session,
    ingress_id: UUID,
    claimed_at: datetime,
) -> str:
    """Route a claimed callback atomically to exactly one payment workflow.

    The workflow inbox insertion and ingress state transition share the
    caller's transaction. No provider I/O occurs in this function.
    """
    entry = db.scalar(
        select(PaymentCallbackIngress)
        .where(
            PaymentCallbackIngress.id == ingress_id,
            PaymentCallbackIngress.status == "processing",
            PaymentCallbackIngress.claimed_at == claimed_at,
        )
        .with_for_update()
    )
    if entry is None:
        return "stale_claim"

    employer_matches = list(
        db.scalars(
            select(Payment)
            .where(
                Payment.provider == entry.provider,
                Payment.provider_environment == entry.provider_environment,
                Payment.provider_reference == entry.provider_reference,
            )
            .limit(2)
        )
    )
    worker_matches = list(
        db.scalars(
            select(WorkerSubscriptionPayment)
            .where(
                WorkerSubscriptionPayment.provider == entry.provider,
                WorkerSubscriptionPayment.provider_environment == entry.provider_environment,
                WorkerSubscriptionPayment.provider_reference == entry.provider_reference,
            )
            .limit(2)
        )
    )

    if len(employer_matches) > 1 or len(worker_matches) > 1:
        return _mark_routing_failed(
            entry,
            "Multiple payments match this provider reference; manual review required.",
        )

    if employer_matches and worker_matches:
        return _mark_routing_failed(
            entry,
            "Provider reference matches both payment workflows; manual review required.",
        )

    if not employer_matches and not worker_matches:
        entry.status = "unmatched"
        entry.claimed_at = None
        entry.target_workflow = None
        entry.target_payment_id = None
        entry.routed_at = None
        entry.available_at = datetime.now(UTC) + CALLBACK_ROUTING_RETRY_DELAY
        entry.last_error = "No matching payment reference is available yet."
        return "unmatched"

    if employer_matches:
        payment = employer_matches[0]
        outcome = _route_employer_callback(db, entry, payment)
        workflow = "employer"
    else:
        payment = worker_matches[0]
        outcome = _route_worker_callback(db, entry, payment)
        workflow = "worker"

    if outcome == "failed":
        return outcome

    entry.status = "routed"
    entry.claimed_at = None
    entry.target_workflow = workflow
    entry.target_payment_id = payment.id
    entry.routed_at = datetime.now(UTC)
    entry.last_error = None
    db.flush()

    return "routed"


def recover_expired_payment_callback_claims(
    db: Session,
    *,
    lease_duration: timedelta = timedelta(minutes=5),
    batch_size: int = 100,
) -> int:
    """Return abandoned routing claims to the durable ingress queue."""
    if lease_duration <= timedelta(0):
        raise ValueError("lease_duration must be positive.")
    if not 1 <= batch_size <= 1000:
        raise ValueError("batch_size must be between 1 and 1000.")

    cutoff = datetime.now(UTC) - lease_duration

    entries = list(
        db.scalars(
            select(PaymentCallbackIngress)
            .where(
                PaymentCallbackIngress.status == "processing",
                PaymentCallbackIngress.claimed_at <= cutoff,
            )
            .order_by(PaymentCallbackIngress.claimed_at, PaymentCallbackIngress.id)
            .with_for_update(skip_locked=True)
            .limit(batch_size)
        )
    )

    now = datetime.now(UTC)
    for entry in entries:
        entry.status = "received"
        entry.claimed_at = None
        entry.available_at = now
        entry.last_error = "An expired routing claim was recovered."

    db.flush()
    return len(entries)
