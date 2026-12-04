from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.phone import normalize_kenyan_mobile
from app.models.identity import User
from app.models.worker_subscription import (
    WorkerSubscriptionPayment,
    WorkerSubscriptionPaymentOutbox,
    WorkerSubscriptionSettings,
)
from app.services.payment_providers import PaymentProvider


class WorkerSubscriptionPaymentError(Exception):
    """Base class for worker subscription payment failures."""


class WorkerSubscriptionPaymentNotFoundError(WorkerSubscriptionPaymentError):
    """Raised when a worker subscription payment cannot be found."""


class WorkerSubscriptionPaymentValidationError(WorkerSubscriptionPaymentError):
    """Raised when payment input or account state is invalid."""


class WorkerSubscriptionPaymentConflictError(WorkerSubscriptionPaymentError):
    """Raised when a payment conflicts with an existing request."""


def _get_active_user(db: Session, user_id: UUID) -> User:
    """Lock and validate the account that is purchasing the subscription."""
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())

    if user is None:
        raise WorkerSubscriptionPaymentNotFoundError("Account not found.")

    if user.account_status != "active":
        raise WorkerSubscriptionPaymentValidationError(
            "An active account is required to make subscription payments."
        )

    if user.phone_verified_at is None:
        raise WorkerSubscriptionPaymentValidationError(
            "Verify your phone number before making subscription payments."
        )

    return user


def initiate_worker_subscription_payment(
    db: Session,
    user_id: UUID,
    *,
    payer_phone: str,
    idempotency_key: str,
    provider: PaymentProvider,
) -> tuple[WorkerSubscriptionPayment, bool]:
    """Create a pending subscription payment and queue provider submission.

    The payment and outbox entry are persisted in the caller's transaction.
    No external provider request is made here. A subscription period is
    granted only after the payment has been independently verified.

    Returns the payment and whether it was newly created.
    """
    try:
        phone = normalize_kenyan_mobile(payer_phone)
    except ValueError as exc:
        raise WorkerSubscriptionPaymentValidationError(str(exc)) from exc

    key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not 8 <= len(key) <= 64:
        raise WorkerSubscriptionPaymentValidationError(
            "The idempotency key must be 8 to 64 characters."
        )

    user = _get_active_user(db, user_id)
    stored_key = f"{user.id}:{key}"

    existing = db.scalar(
        select(WorkerSubscriptionPayment).where(
            WorkerSubscriptionPayment.idempotency_key == stored_key
        )
    )

    if existing is not None:
        if existing.payer_phone != phone:
            raise WorkerSubscriptionPaymentConflictError(
                "This idempotency key was already used for a different payment request."
            )
        return existing, False

    pending = db.scalar(
        select(WorkerSubscriptionPayment.id)
        .where(
            WorkerSubscriptionPayment.user_id == user.id,
            WorkerSubscriptionPayment.status == "pending",
        )
        .limit(1)
    )

    if pending is not None:
        raise WorkerSubscriptionPaymentConflictError(
            "A worker subscription payment is already awaiting confirmation."
        )

    subscription_settings = db.scalar(
        select(WorkerSubscriptionSettings)
        .where(WorkerSubscriptionSettings.id == 1)
        .with_for_update()
    )

    if subscription_settings is None:
        raise WorkerSubscriptionPaymentConflictError(
            "Worker subscription settings have not been initialized."
        )

    payment = WorkerSubscriptionPayment(
        user_id=user.id,
        provider=provider.name,
        provider_environment=provider.environment,
        idempotency_key=stored_key,
        amount=subscription_settings.subscription_price,
        currency_code=subscription_settings.currency_code,
        subscription_duration_days=(subscription_settings.subscription_duration_days),
        grace_period_days=subscription_settings.grace_period_days,
        payer_phone=phone,
        status="pending",
    )
    db.add(payment)
    db.flush()

    outbox_entry = WorkerSubscriptionPaymentOutbox(
        payment_id=payment.id,
        status="queued",
    )
    db.add(outbox_entry)
    db.flush()

    return payment, True


def get_worker_subscription_payment(
    db: Session,
    user_id: UUID,
    payment_id: UUID,
) -> WorkerSubscriptionPayment:
    """Retrieve a worker subscription payment owned by the requesting user."""
    payment = db.scalar(
        select(WorkerSubscriptionPayment).where(
            WorkerSubscriptionPayment.id == payment_id,
            WorkerSubscriptionPayment.user_id == user_id,
        )
    )

    if payment is None:
        raise WorkerSubscriptionPaymentNotFoundError("Payment not found.")

    return payment
