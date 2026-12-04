"""Verify worker subscription callbacks and grant subscription periods."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.identity import User
from app.models.payment_receipt import PaymentReceipt
from app.models.worker_subscription import (
    WorkerSubscription,
    WorkerSubscriptionCallbackInbox,
    WorkerSubscriptionPayment,
    WorkerSubscriptionPaymentEvent,
    WorkerSubscriptionPeriod,
)
from app.services.payment_providers import (
    InvalidPaymentProviderResponse,
    PaymentProvider,
    PaymentProviderError,
    StkCallback,
    parse_stk_callback,
    validate_stk_status,
)
from app.services.payment_receipts import reserve_payment_receipt

CALLBACK_RETRY_DELAY = timedelta(minutes=2)
CANCELLED_BY_USER = 1032


def _callback_data(callback: StkCallback) -> dict[str, Any]:
    """Return the minimal sanitized callback representation."""
    return {
        "result_code": callback.result_code,
        "amount": None if callback.amount is None else str(callback.amount),
        "receipt": callback.receipt,
    }


def _callback_from_data(reference: str, data: Any) -> StkCallback:
    """Restore and validate a callback from its stored representation."""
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


def record_worker_subscription_event(
    db: Session,
    provider: PaymentProvider,
    event_type: str,
    outcome: str,
    payload: Any,
    payment_id: UUID | None = None,
) -> None:
    """Persist a sanitized worker payment audit event."""
    safe_payload = payload if isinstance(payload, dict) else {"note": "non-object payload"}

    db.add(
        WorkerSubscriptionPaymentEvent(
            payment_id=payment_id,
            provider=provider.name,
            event_type=event_type,
            outcome=outcome,
            payload=safe_payload,
        )
    )
    db.flush()


def _lock_payment(
    db: Session,
    payment_id: UUID,
) -> WorkerSubscriptionPayment | None:
    """Lock the account before its payment to serialize subscription grants."""
    user_id = db.scalar(
        select(WorkerSubscriptionPayment.user_id).where(WorkerSubscriptionPayment.id == payment_id)
    )
    if user_id is None:
        return None

    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        return None

    return db.scalar(
        select(WorkerSubscriptionPayment)
        .where(WorkerSubscriptionPayment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def grant_verified_worker_subscription(
    db: Session,
    payment: WorkerSubscriptionPayment,
    receipt: str,
    verified_at: datetime,
) -> bool:
    """Grant a verified subscription period atomically with receipt reservation."""
    if payment.status != "pending":
        return False

    try:
        with db.begin_nested():
            existing_period = db.scalar(
                select(WorkerSubscriptionPeriod.id).where(
                    WorkerSubscriptionPeriod.payment_id == payment.id
                )
            )
            if existing_period is not None:
                return False

            # Reserve the globally unique receipt before creating a subscription.
            # A receipt conflict must not leave an empty subscription behind.
            if not reserve_payment_receipt(
                db,
                workflow="worker",
                payment_id=payment.id,
                provider=payment.provider,
                provider_environment=payment.provider_environment,
                receipt_number=receipt,
            ):
                return False

            subscription = db.scalar(
                select(WorkerSubscription)
                .where(WorkerSubscription.user_id == payment.user_id)
                .with_for_update()
            )

            if subscription is None:
                subscription = WorkerSubscription(
                    user_id=payment.user_id,
                    paid_through_at=None,
                )
                db.add(subscription)
                db.flush()

            previous_paid_through = subscription.paid_through_at
            starts_at = (
                max(verified_at, previous_paid_through)
                if previous_paid_through is not None
                else verified_at
            )
            ends_at = starts_at + timedelta(days=payment.subscription_duration_days)

            payment.status = "succeeded"
            payment.verified_at = verified_at
            subscription.paid_through_at = ends_at

            db.add(
                WorkerSubscriptionPeriod(
                    subscription_id=subscription.id,
                    user_id=payment.user_id,
                    payment_id=payment.id,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    grace_period_days=payment.grace_period_days,
                    granted_at=verified_at,
                )
            )
            db.flush()

    except IntegrityError:
        return False

    return True


def _process_parsed_callback(
    db: Session,
    provider: PaymentProvider,
    callback: StkCallback,
    audit_payload: dict[str, Any],
) -> str:
    """Verify a callback independently before granting a subscription."""
    payment_id = db.scalar(
        select(WorkerSubscriptionPayment.id).where(
            WorkerSubscriptionPayment.provider == provider.name,
            WorkerSubscriptionPayment.provider_environment == provider.environment,
            WorkerSubscriptionPayment.provider_reference == callback.checkout_request_id,
        )
    )

    if payment_id is None:
        record_worker_subscription_event(db, provider, "callback", "unknown_payment", audit_payload)
        return "unknown_payment"

    def finish(outcome: str) -> str:
        record_worker_subscription_event(
            db,
            provider,
            "callback",
            outcome,
            audit_payload,
            payment_id,
        )
        return outcome

    snapshot = db.scalar(
        select(WorkerSubscriptionPayment)
        .where(WorkerSubscriptionPayment.id == payment_id)
        .execution_options(populate_existing=True)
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

        if payment.status == "pending":
            payment.status = "cancelled" if callback.result_code == CANCELLED_BY_USER else "failed"
            db.flush()

        return finish("payment_failed")

    if callback.amount is None or callback.amount != snapshot.amount or not callback.receipt:
        return finish("rejected_invalid_success")

    try:
        status = validate_stk_status(provider.query_stk_status(callback.checkout_request_id))
    except InvalidPaymentProviderResponse:
        record_worker_subscription_event(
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
    record_worker_subscription_event(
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
        receipt_owner.workflow != "worker" or receipt_owner.payment_id != payment_id
    ):
        return finish("duplicate_receipt")

    if not grant_verified_worker_subscription(
        db,
        payment,
        callback.receipt,
        now,
    ):
        # A concurrent workflow may have reserved the receipt after the
        # initial lookup. Recheck before classifying the failed grant.
        receipt_owner = db.scalar(
            select(PaymentReceipt).where(
                PaymentReceipt.provider == payment.provider,
                PaymentReceipt.provider_environment == payment.provider_environment,
                PaymentReceipt.receipt_number == callback.receipt,
            )
        )
        if receipt_owner is not None and (
            receipt_owner.workflow != "worker" or receipt_owner.payment_id != payment_id
        ):
            return finish("duplicate_receipt")

        return finish("needs_review")

    return finish("granted")


def receive_worker_subscription_callback(
    db: Session,
    provider: PaymentProvider,
    payload: Any,
) -> tuple[UUID | None, str]:
    """Persist a sanitized callback idempotently for asynchronous processing."""
    try:
        callback = parse_stk_callback(payload)
    except PaymentProviderError:
        record_worker_subscription_event(
            db,
            provider,
            "callback",
            "malformed",
            {"note": "unparseable payload"},
        )
        return None, "malformed"

    payment_id = db.scalar(
        select(WorkerSubscriptionPayment.id).where(
            WorkerSubscriptionPayment.provider == provider.name,
            WorkerSubscriptionPayment.provider_environment == provider.environment,
            WorkerSubscriptionPayment.provider_reference == callback.checkout_request_id,
        )
    )

    statement = (
        pg_insert(WorkerSubscriptionCallbackInbox)
        .values(
            payment_id=payment_id,
            provider=provider.name,
            provider_environment=provider.environment,
            provider_reference=callback.checkout_request_id,
            callback_data=_callback_data(callback),
            status="received" if payment_id is not None else "unmatched",
            available_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(
            index_elements=[
                WorkerSubscriptionCallbackInbox.provider,
                WorkerSubscriptionCallbackInbox.provider_environment,
                WorkerSubscriptionCallbackInbox.provider_reference,
            ]
        )
        .returning(WorkerSubscriptionCallbackInbox.id)
    )

    inserted_id = db.scalar(statement)
    db.flush()

    if inserted_id is not None:
        return inserted_id, "accepted"

    existing = db.scalar(
        select(WorkerSubscriptionCallbackInbox)
        .where(
            WorkerSubscriptionCallbackInbox.provider == provider.name,
            WorkerSubscriptionCallbackInbox.provider_environment == provider.environment,
            WorkerSubscriptionCallbackInbox.provider_reference == callback.checkout_request_id,
        )
        .with_for_update()
    )
    if existing is None:
        raise RuntimeError("Worker callback inbox conflict could not be resolved.")

    if existing.payment_id not in (None, payment_id):
        record_worker_subscription_event(
            db,
            provider,
            "callback",
            "inbox_payment_conflict",
            {"note": "existing callback is associated with another payment"},
        )
        return existing.id, "conflict"

    if existing.payment_id is None and payment_id is not None:
        existing.payment_id = payment_id
        if existing.status == "unmatched":
            existing.status = "received"
            existing.available_at = datetime.now(UTC)
            existing.claimed_at = None
            existing.last_error = None
        db.flush()

    return existing.id, "duplicate"


def _claim_callback_entry(
    db: Session,
    entry: WorkerSubscriptionCallbackInbox,
    now: datetime,
) -> datetime | None:
    """Claim one eligible worker callback while its row is locked."""
    if entry.status not in {"received", "unmatched"} or entry.available_at > now:
        return None

    payment_id = db.scalar(
        select(WorkerSubscriptionPayment.id).where(
            WorkerSubscriptionPayment.provider == entry.provider,
            WorkerSubscriptionPayment.provider_environment == entry.provider_environment,
            WorkerSubscriptionPayment.provider_reference == entry.provider_reference,
        )
    )

    entry.payment_id = payment_id
    entry.status = "processing"
    entry.claimed_at = now
    entry.attempt_count += 1
    entry.last_error = None
    db.flush()
    return now


def claim_worker_subscription_callback_inbox_entry(
    db: Session,
    provider: PaymentProvider,
    inbox_id: UUID,
) -> datetime | None:
    """Claim one specific due worker callback. Commit before processing."""
    now = datetime.now(UTC)
    entry = db.scalar(
        select(WorkerSubscriptionCallbackInbox)
        .where(WorkerSubscriptionCallbackInbox.id == inbox_id)
        .with_for_update()
    )
    if (
        entry is None
        or entry.provider != provider.name
        or entry.provider_environment != provider.environment
    ):
        return None

    return _claim_callback_entry(db, entry, now)


def claim_next_worker_subscription_callback(
    db: Session,
    provider: PaymentProvider,
) -> tuple[UUID, datetime] | None:
    """Claim the next due worker callback without waiting on another worker."""
    now = datetime.now(UTC)
    entry = db.scalar(
        select(WorkerSubscriptionCallbackInbox)
        .where(
            WorkerSubscriptionCallbackInbox.provider == provider.name,
            WorkerSubscriptionCallbackInbox.provider_environment == provider.environment,
            WorkerSubscriptionCallbackInbox.status.in_(("received", "unmatched")),
            WorkerSubscriptionCallbackInbox.available_at <= now,
        )
        .order_by(
            WorkerSubscriptionCallbackInbox.available_at,
            WorkerSubscriptionCallbackInbox.received_at,
            WorkerSubscriptionCallbackInbox.id,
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


def process_claimed_worker_subscription_callback(
    db: Session,
    provider: PaymentProvider,
    inbox_id: UUID,
    claimed_at: datetime,
) -> str:
    """Process a committed worker callback claim using its lease token."""
    entry = db.scalar(
        select(WorkerSubscriptionCallbackInbox).where(
            WorkerSubscriptionCallbackInbox.id == inbox_id,
            WorkerSubscriptionCallbackInbox.provider == provider.name,
            WorkerSubscriptionCallbackInbox.provider_environment == provider.environment,
            WorkerSubscriptionCallbackInbox.status == "processing",
            WorkerSubscriptionCallbackInbox.claimed_at == claimed_at,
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
            update(WorkerSubscriptionCallbackInbox)
            .where(
                WorkerSubscriptionCallbackInbox.id == inbox_id,
                WorkerSubscriptionCallbackInbox.status == "processing",
                WorkerSubscriptionCallbackInbox.claimed_at == claimed_at,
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
        update(WorkerSubscriptionCallbackInbox)
        .where(
            WorkerSubscriptionCallbackInbox.id == inbox_id,
            WorkerSubscriptionCallbackInbox.status == "processing",
            WorkerSubscriptionCallbackInbox.claimed_at == claimed_at,
        )
        .values(**values)
    )
    db.flush()

    return outcome if result.rowcount else "stale_claim"


def recover_expired_worker_subscription_callback_claims(
    db: Session,
    *,
    lease_duration: timedelta = timedelta(minutes=5),
    batch_size: int = 100,
) -> int:
    """Return expired worker callback claims to the retry queue."""
    if not isinstance(lease_duration, timedelta) or lease_duration.total_seconds() <= 0:
        raise ValueError("lease_duration must be positive.")

    if isinstance(batch_size, bool) or not isinstance(batch_size, int):
        raise ValueError("batch_size must be a positive integer.")

    if batch_size < 1:
        raise ValueError("batch_size must be a positive integer.")

    now = datetime.now(UTC)
    expired_ids = db.scalars(
        select(WorkerSubscriptionCallbackInbox.id)
        .where(
            WorkerSubscriptionCallbackInbox.status == "processing",
            WorkerSubscriptionCallbackInbox.claimed_at <= now - lease_duration,
        )
        .order_by(WorkerSubscriptionCallbackInbox.claimed_at)
        .with_for_update(skip_locked=True)
        .limit(batch_size)
    ).all()

    if not expired_ids:
        return 0

    result = db.execute(
        update(WorkerSubscriptionCallbackInbox)
        .where(
            WorkerSubscriptionCallbackInbox.id.in_(expired_ids),
            WorkerSubscriptionCallbackInbox.status == "processing",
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
