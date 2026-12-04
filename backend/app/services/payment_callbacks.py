from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.employer import EmployerProfile
from app.models.job_advertisement import (
    EmployerPostingCreditEntry,
    Payment,
    PaymentCallbackInbox,
    PaymentEvent,
)
from app.models.payment_receipt import PaymentReceipt
from app.services.payment_providers import (
    InvalidPaymentProviderResponse,
    PaymentProvider,
    PaymentProviderError,
    StkCallback,
    parse_stk_callback,
    validate_stk_status,
)
from app.services.payment_receipts import reserve_payment_receipt

CANCELLED_BY_USER = 1032
CALLBACK_RETRY_DELAY = timedelta(seconds=60)


def _redact(payload: Any) -> Any:
    """Copy a payload with payer phone numbers masked before it is stored."""
    if isinstance(payload, dict):
        if payload.get("Name") == "PhoneNumber" and "Value" in payload:
            return {**payload, "Value": "[redacted]"}
        return {key: _redact(value) for key, value in payload.items()}
    if isinstance(payload, list):
        return [_redact(value) for value in payload]
    return payload


def _callback_data(callback: StkCallback) -> dict[str, Any]:
    """Return only the fields needed to process a callback."""
    return {
        "result_code": callback.result_code,
        "amount": None if callback.amount is None else str(callback.amount),
        "receipt": callback.receipt,
    }


def _callback_from_data(reference: str, data: Any) -> StkCallback:
    """Restore and validate a callback from the sanitized inbox representation."""
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 160:
        raise ValueError("Invalid stored callback reference.")

    if not isinstance(data, dict):
        raise ValueError("Invalid stored callback data.")

    result_code = data.get("result_code")
    amount_value = data.get("amount")
    receipt = data.get("receipt")

    if isinstance(result_code, bool) or not isinstance(result_code, int):
        raise ValueError("Invalid stored callback result code.")

    amount = None
    if amount_value is not None:
        if not isinstance(amount_value, str):
            raise ValueError("Invalid stored callback amount.")
        try:
            amount = Decimal(amount_value)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Invalid stored callback amount.") from exc
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid stored callback amount.")

    if receipt is not None and (
        not isinstance(receipt, str) or not receipt.strip() or len(receipt) > 40
    ):
        raise ValueError("Invalid stored callback receipt.")

    return StkCallback(
        checkout_request_id=reference,
        result_code=result_code,
        amount=amount,
        receipt=receipt,
    )


def record_event(
    db: Session,
    provider: PaymentProvider,
    event_type: str,
    outcome: str,
    payload: Any,
    payment_id: UUID | None = None,
) -> None:
    db.add(
        PaymentEvent(
            payment_id=payment_id,
            provider=provider.name,
            event_type=event_type,
            outcome=outcome,
            payload=_redact(payload),
        )
    )
    db.flush()


def grant_verified_payment(
    db: Session,
    payment: Payment,
    receipt: str,
    verified_at: datetime,
    *,
    callback_received_at: datetime | None = None,
) -> bool:
    """Mark a verified payment succeeded and grant its credits in one savepoint."""
    if not payment.credits_to_grant:
        return False

    entry_type = (
        "initial_grant" if payment.purpose == "initial_employer_package" else "additional_purchase"
    )
    try:
        with db.begin_nested():
            if not reserve_payment_receipt(
                db,
                workflow="employer",
                payment_id=payment.id,
                provider=payment.provider,
                provider_environment=payment.provider_environment,
                receipt_number=receipt,
            ):
                return False

            payment.status = "succeeded"
            payment.verified_at = verified_at
            if callback_received_at is not None:
                payment.callback_received_at = callback_received_at
            payment.mpesa_receipt_number = receipt
            db.add(
                EmployerPostingCreditEntry(
                    employer_profile_id=payment.employer_profile_id,
                    entry_type=entry_type,
                    credit_delta=payment.credits_to_grant,
                    payment_id=payment.id,
                )
            )
            db.flush()
    except IntegrityError:
        return False
    return True


def _lock_payment(db: Session, payment_id: UUID) -> Payment | None:
    """Lock the employer and then payment, following the established lock order."""
    employer_id = db.scalar(select(Payment.employer_profile_id).where(Payment.id == payment_id))
    if employer_id is None:
        return None

    db.scalar(select(EmployerProfile.id).where(EmployerProfile.id == employer_id).with_for_update())
    return db.scalar(
        select(Payment)
        .where(Payment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _process_parsed_callback(
    db: Session,
    provider: PaymentProvider,
    callback: StkCallback,
    audit_payload: dict[str, Any],
) -> str:
    """Process a parsed callback; provider I/O occurs before payment locks."""
    payment_id = db.scalar(
        select(Payment.id).where(
            Payment.provider == provider.name,
            Payment.provider_environment == provider.environment,
            Payment.provider_reference == callback.checkout_request_id,
        )
    )
    if payment_id is None:
        record_event(db, provider, "callback", "unknown_payment", audit_payload)
        return "unknown_payment"

    def finish(outcome: str) -> str:
        record_event(db, provider, "callback", outcome, audit_payload, payment_id)
        return outcome

    snapshot = db.scalar(
        select(Payment).where(Payment.id == payment_id).execution_options(populate_existing=True)
    )
    if snapshot is None:
        return finish("unknown_payment")

    if snapshot.status == "succeeded":
        return finish("duplicate")

    if callback.result_code != 0:
        payment = _lock_payment(db, payment_id)
        if payment is None:
            return finish("unknown_payment")
        if payment.status == "succeeded":
            return finish("duplicate")

        now = datetime.now(UTC)
        payment.callback_received_at = now
        if payment.status == "pending":
            payment.status = "cancelled" if callback.result_code == CANCELLED_BY_USER else "failed"
        db.flush()
        return finish("payment_failed")

    if callback.amount is None or callback.amount != snapshot.amount or not callback.receipt:
        return finish("rejected_invalid_success")

    try:
        status = validate_stk_status(provider.query_stk_status(callback.checkout_request_id))
    except InvalidPaymentProviderResponse:
        record_event(
            db,
            provider,
            "status_query",
            "invalid_provider_response",
            {"source": "callback", "note": "malformed provider status"},
            payment_id,
        )
        return finish("needs_review")
    except PaymentProviderError:
        return finish("verification_unavailable")

    payment = _lock_payment(db, payment_id)
    if payment is None:
        return finish("unknown_payment")
    if payment.status == "succeeded":
        return finish("duplicate")

    now = datetime.now(UTC)
    record_event(
        db,
        provider,
        "status_query",
        "queried",
        {
            "result_code": status.result_code,
            "amount": None if status.amount is None else str(status.amount),
            "receipt": status.receipt,
        },
        payment_id,
    )

    if (
        callback.amount != payment.amount
        or status.result_code != 0
        or status.amount != payment.amount
        or status.receipt != callback.receipt
    ):
        return finish("verification_failed")

    receipt_owner = db.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.provider == payment.provider,
            PaymentReceipt.provider_environment == payment.provider_environment,
            PaymentReceipt.receipt_number == callback.receipt,
        )
    )
    if receipt_owner is not None and (
        receipt_owner.workflow != "employer" or receipt_owner.payment_id != payment_id
    ):
        return finish("duplicate_receipt")

    if not grant_verified_payment(
        db,
        payment,
        callback.receipt,
        now,
        callback_received_at=now,
    ):
        return finish("needs_review")

    return finish("granted")


def receive_mpesa_callback(
    db: Session,
    provider: PaymentProvider,
    payload: Any,
) -> tuple[UUID | None, str]:
    """Validate and durably store a sanitized callback before acknowledging it.

    Returns (inbox_id, outcome). Malformed callbacks are audited but not queued.
    """
    try:
        callback = parse_stk_callback(payload)
    except PaymentProviderError:
        record_event(
            db,
            provider,
            "callback",
            "malformed",
            {"note": "unparseable payload"},
        )
        return None, "malformed"

    payment_id = db.scalar(
        select(Payment.id).where(
            Payment.provider == provider.name,
            Payment.provider_environment == provider.environment,
            Payment.provider_reference == callback.checkout_request_id,
        )
    )

    inbox_entry = PaymentCallbackInbox(
        payment_id=payment_id,
        provider=provider.name,
        provider_environment=provider.environment,
        provider_reference=callback.checkout_request_id,
        callback_data=_callback_data(callback),
        status="received" if payment_id is not None else "unmatched",
    )
    db.add(inbox_entry)
    db.flush()

    return inbox_entry.id, "accepted"


def process_mpesa_callback(
    db: Session,
    provider: PaymentProvider,
    payload: Any,
) -> str:
    """Backward-compatible direct callback processing interface."""
    try:
        callback = parse_stk_callback(payload)
    except PaymentProviderError:
        record_event(
            db,
            provider,
            "callback",
            "malformed",
            {"note": "unparseable payload"},
        )
        return "malformed"

    return _process_parsed_callback(
        db,
        provider,
        callback,
        _redact(payload),
    )


def _claim_callback_entry(
    db: Session,
    entry: PaymentCallbackInbox,
    now: datetime,
) -> datetime | None:
    """Claim an eligible callback while its row is locked."""
    if entry.status not in {"received", "unmatched"}:
        return None

    if entry.available_at > now:
        return None

    payment_id = db.scalar(
        select(Payment.id).where(
            Payment.provider == entry.provider,
            Payment.provider_environment == entry.provider_environment,
            Payment.provider_reference == entry.provider_reference,
        )
    )

    entry.payment_id = payment_id
    entry.status = "processing"
    entry.claimed_at = now
    entry.attempt_count += 1
    entry.last_error = None
    db.flush()
    return now


def claim_callback_inbox_entry(
    db: Session,
    provider: PaymentProvider,
    inbox_id: UUID,
) -> datetime | None:
    """Claim one specific due callback. Commit before processing it."""
    now = datetime.now(UTC)
    entry = db.scalar(
        select(PaymentCallbackInbox).where(PaymentCallbackInbox.id == inbox_id).with_for_update()
    )
    if (
        entry is None
        or entry.provider != provider.name
        or entry.provider_environment != provider.environment
    ):
        return None

    return _claim_callback_entry(db, entry, now)


def claim_next_callback_inbox_entry(
    db: Session,
    provider: PaymentProvider,
) -> tuple[UUID, datetime] | None:
    """Claim the next due callback without waiting on another worker."""
    now = datetime.now(UTC)
    entry = db.scalar(
        select(PaymentCallbackInbox)
        .where(
            PaymentCallbackInbox.provider == provider.name,
            PaymentCallbackInbox.provider_environment == provider.environment,
            PaymentCallbackInbox.status.in_(("received", "unmatched")),
            PaymentCallbackInbox.available_at <= now,
        )
        .order_by(
            PaymentCallbackInbox.available_at,
            PaymentCallbackInbox.received_at,
            PaymentCallbackInbox.id,
        )
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if entry is None:
        return None

    claimed_at = _claim_callback_entry(db, entry, now)
    if claimed_at is None:
        return None

    return entry.id, claimed_at


def process_claimed_callback_inbox_entry(
    db: Session,
    provider: PaymentProvider,
    inbox_id: UUID,
    claimed_at: datetime,
) -> str:
    """Process a committed callback claim without locking its inbox row.

    The claimed_at value acts as a lease token. Final state changes are
    conditional on the same lease still being active.
    """
    entry = db.scalar(
        select(PaymentCallbackInbox).where(
            PaymentCallbackInbox.id == inbox_id,
            PaymentCallbackInbox.provider == provider.name,
            PaymentCallbackInbox.provider_environment == provider.environment,
            PaymentCallbackInbox.status == "processing",
            PaymentCallbackInbox.claimed_at == claimed_at,
        )
    )
    if entry is None:
        return "stale_claim"

    try:
        callback = _callback_from_data(
            entry.provider_reference,
            entry.callback_data,
        )
    except ValueError:
        result = db.execute(
            update(PaymentCallbackInbox)
            .where(
                PaymentCallbackInbox.id == inbox_id,
                PaymentCallbackInbox.status == "processing",
                PaymentCallbackInbox.claimed_at == claimed_at,
            )
            .values(
                status="failed",
                claimed_at=None,
                last_error="Stored callback data failed validation.",
            )
        )
        db.flush()
        return "invalid_stored_callback" if result.rowcount else "stale_claim"

    outcome = _process_parsed_callback(
        db,
        provider,
        callback,
        _callback_data(callback),
    )

    now = datetime.now(UTC)
    values: dict[str, Any] = {"claimed_at": None}

    if outcome == "unknown_payment":
        values.update(
            status="unmatched",
            payment_id=None,
            available_at=now + CALLBACK_RETRY_DELAY,
            last_error="Payment checkout reference has not been matched yet.",
        )
    elif outcome == "verification_unavailable":
        values.update(
            status="received",
            available_at=now + CALLBACK_RETRY_DELAY,
            last_error="Provider verification is temporarily unavailable.",
        )
    else:
        values.update(
            status="processed",
            processed_at=now,
            last_error=None,
        )

    result = db.execute(
        update(PaymentCallbackInbox)
        .where(
            PaymentCallbackInbox.id == inbox_id,
            PaymentCallbackInbox.status == "processing",
            PaymentCallbackInbox.claimed_at == claimed_at,
        )
        .values(**values)
    )
    db.flush()

    return outcome if result.rowcount else "stale_claim"


def recover_expired_callback_claims(
    db: Session,
    *,
    lease_duration: timedelta = timedelta(minutes=5),
    batch_size: int = 100,
) -> int:
    """Return expired callback claims to the retry queue.

    Unlike payment initiation, callback processing is safe to retry because
    payment verification and credit granting are independently idempotent.
    """
    if not isinstance(lease_duration, timedelta) or lease_duration.total_seconds() <= 0:
        raise ValueError("lease_duration must be positive.")

    if isinstance(batch_size, bool) or not isinstance(batch_size, int):
        raise ValueError("batch_size must be a positive integer.")

    if batch_size < 1:
        raise ValueError("batch_size must be a positive integer.")

    now = datetime.now(UTC)
    expired_ids = db.scalars(
        select(PaymentCallbackInbox.id)
        .where(
            PaymentCallbackInbox.status == "processing",
            PaymentCallbackInbox.claimed_at <= now - lease_duration,
        )
        .order_by(PaymentCallbackInbox.claimed_at)
        .with_for_update(skip_locked=True)
        .limit(batch_size)
    ).all()

    if not expired_ids:
        return 0

    result = db.execute(
        update(PaymentCallbackInbox)
        .where(
            PaymentCallbackInbox.id.in_(expired_ids),
            PaymentCallbackInbox.status == "processing",
        )
        .values(
            status="received",
            claimed_at=None,
            available_at=now,
            last_error="Previous callback-processing lease expired.",
        )
    )
    db.flush()
    return result.rowcount or 0
