"""Durable payment initiation dispatch and recovery operations."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.job_advertisement import (
    Payment,
    PaymentCallbackInbox,
    PaymentInitiationOutbox,
)
from app.services.payment_providers import (
    PaymentProvider,
    StkPushRequest,
    StkPushResult,
)


@dataclass(frozen=True)
class PaymentDispatchClaim:
    """Snapshot of a payment safely claimed for provider submission."""

    outbox_id: UUID
    payment_id: UUID
    claimed_at: datetime
    provider: str
    provider_environment: str
    amount: Decimal
    currency_code: str
    payer_phone: str
    reference: str


def claim_next_payment(
    db: Session,
    provider: PaymentProvider,
) -> PaymentDispatchClaim | None:
    """Claim the next valid due entry, quarantining invalid entries."""
    while True:
        now = datetime.now(UTC)

        row = db.execute(
            select(PaymentInitiationOutbox, Payment)
            .join(Payment, Payment.id == PaymentInitiationOutbox.payment_id)
            .where(
                PaymentInitiationOutbox.status == "queued",
                PaymentInitiationOutbox.available_at <= now,
                Payment.provider == provider.name,
                Payment.provider_environment == provider.environment,
            )
            .order_by(
                PaymentInitiationOutbox.available_at,
                PaymentInitiationOutbox.created_at,
            )
            .with_for_update(of=PaymentInitiationOutbox, skip_locked=True)
            .limit(1)
        ).first()

        if row is None:
            return None

        outbox, payment = row

        if (
            payment.status != "pending"
            or payment.provider != provider.name
            or payment.provider_environment != provider.environment
            or payment.provider_reference is not None
            or not payment.payer_phone
        ):
            outbox.status = "uncertain"
            outbox.claimed_at = None
            outbox.last_error = "Payment state or provider configuration requires investigation."
            db.flush()
            continue

        outbox.status = "processing"
        outbox.attempt_count += 1
        outbox.claimed_at = now
        outbox.last_error = None

        return PaymentDispatchClaim(
            outbox_id=outbox.id,
            payment_id=payment.id,
            claimed_at=now,
            provider=payment.provider,
            provider_environment=payment.provider_environment,
            amount=payment.amount,
            currency_code=payment.currency_code,
            payer_phone=payment.payer_phone,
            reference=str(payment.id),
        )


def build_stk_push_request(claim: PaymentDispatchClaim) -> StkPushRequest:
    """Build the provider request from the immutable payment snapshot."""
    return StkPushRequest(
        amount=claim.amount,
        currency_code=claim.currency_code,
        payer_phone=claim.payer_phone,
        reference=claim.reference,
        description="MafundiPro posting credits",
    )


def record_submission_success(
    db: Session,
    claim: PaymentDispatchClaim,
    result: StkPushResult,
) -> bool:
    """Persist provider acceptance and release callbacks received early."""
    checkout_id = result.checkout_request_id
    merchant_id = result.merchant_request_id

    if not isinstance(checkout_id, str) or not checkout_id.strip() or len(checkout_id) > 160:
        raise ValueError("Provider returned an invalid checkout reference.")

    if merchant_id is not None and (
        not isinstance(merchant_id, str) or not merchant_id.strip() or len(merchant_id) > 160
    ):
        raise ValueError("Provider returned an invalid merchant reference.")

    outbox = db.scalar(
        select(PaymentInitiationOutbox)
        .where(PaymentInitiationOutbox.id == claim.outbox_id)
        .with_for_update()
    )
    if outbox is None or outbox.status != "processing" or outbox.claimed_at != claim.claimed_at:
        return False

    payment = db.scalar(select(Payment).where(Payment.id == claim.payment_id).with_for_update())
    if (
        payment is None
        or payment.status != "pending"
        or payment.provider != claim.provider
        or payment.provider_environment != claim.provider_environment
        or payment.provider_reference is not None
    ):
        outbox.status = "uncertain"
        outbox.claimed_at = None
        outbox.last_error = "Payment changed during provider submission; manual review required."
        return False

    payment.provider_reference = checkout_id

    metadata = dict(payment.provider_metadata or {})
    if merchant_id is not None:
        metadata["merchant_request_id"] = merchant_id
    payment.provider_metadata = metadata

    now = datetime.now(UTC)
    db.execute(
        update(PaymentCallbackInbox)
        .where(
            PaymentCallbackInbox.provider == payment.provider,
            PaymentCallbackInbox.provider_environment == payment.provider_environment,
            PaymentCallbackInbox.provider_reference == checkout_id,
            PaymentCallbackInbox.status == "unmatched",
        )
        .values(
            payment_id=payment.id,
            status="received",
            available_at=now,
            last_error=None,
        )
    )

    outbox.status = "submitted"
    outbox.claimed_at = None
    outbox.last_error = None
    return True


def record_submission_uncertain(
    db: Session,
    claim: PaymentDispatchClaim,
    error: Exception,
) -> bool:
    """Record an ambiguous provider outcome without making it retryable."""
    outbox = db.scalar(
        select(PaymentInitiationOutbox)
        .where(PaymentInitiationOutbox.id == claim.outbox_id)
        .with_for_update()
    )
    if outbox is None or outbox.status != "processing" or outbox.claimed_at != claim.claimed_at:
        return False

    # Store only the exception type. Exception messages can contain phone
    # numbers, provider payloads, credentials, or other sensitive information.
    error_type = type(error).__name__[:80]
    outbox.status = "uncertain"
    outbox.claimed_at = None
    outbox.last_error = (f"Provider submission outcome is uncertain ({error_type}).")[:500]
    return True


def mark_expired_claims_uncertain(
    db: Session,
    *,
    lease_duration: timedelta = timedelta(minutes=5),
    batch_size: int = 100,
) -> int:
    """Move a bounded batch of abandoned claims to uncertain; never resubmit them."""
    if not isinstance(lease_duration, timedelta) or lease_duration.total_seconds() <= 0:
        raise ValueError("Lease duration must be positive.")

    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("Batch size must be a positive integer.")

    cutoff = datetime.now(UTC) - lease_duration
    entries = db.scalars(
        select(PaymentInitiationOutbox)
        .where(
            PaymentInitiationOutbox.status == "processing",
            PaymentInitiationOutbox.claimed_at < cutoff,
        )
        .order_by(
            PaymentInitiationOutbox.claimed_at,
            PaymentInitiationOutbox.created_at,
        )
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    ).all()

    for entry in entries:
        entry.status = "uncertain"
        entry.claimed_at = None
        entry.last_error = "Processing lease expired; provider outcome requires investigation."

    return len(entries)
