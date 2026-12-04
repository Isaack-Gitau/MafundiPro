from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.phone import normalize_kenyan_mobile
from app.models.employer import EmployerProfile
from app.models.job_advertisement import (
    JobAdSettings,
    Payment,
    PaymentInitiationOutbox,
)
from app.services.account_eligibility import require_phone_verified_account
from app.services.payment_providers import PaymentProvider

INITIAL_PURPOSE = "initial_employer_package"
ADDITIONAL_PURPOSE = "additional_posting_credit"
PURPOSES = {INITIAL_PURPOSE, ADDITIONAL_PURPOSE}


class PaymentError(Exception):
    """Base class for payment failures."""


class PaymentNotFoundError(PaymentError):
    """Raised when a payment or employer profile does not exist."""


class PaymentValidationError(PaymentError):
    """Raised when payment input or account state is invalid."""


class PaymentConflictError(PaymentError):
    """Raised when a payment conflicts with existing payments."""


def _get_active_employer(db: Session, user_id: UUID) -> EmployerProfile:
    """Retrieve and lock the user's employer profile after checking account state."""
    employer = db.scalar(
        select(EmployerProfile).where(EmployerProfile.user_id == user_id).with_for_update()
    )
    if employer is None:
        raise PaymentNotFoundError("Create an employer profile before making payments.")

    require_phone_verified_account(db, user_id)

    return employer


def initiate_payment(
    db: Session,
    user_id: UUID,
    *,
    purpose: str,
    payer_phone: str,
    idempotency_key: str,
    provider: PaymentProvider,
) -> tuple[Payment, bool]:
    """Create a pending payment and queue its provider submission.

    The payment and its outbox record are persisted in the caller's transaction.
    No external provider request is made here. Credits are granted only after
    a verified payment confirmation.

    Returns the payment and whether it was newly created.
    """
    if purpose not in PURPOSES:
        raise PaymentValidationError("Select a valid payment purpose.")

    try:
        phone = normalize_kenyan_mobile(payer_phone)
    except ValueError as exc:
        raise PaymentValidationError(str(exc)) from exc

    key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not 8 <= len(key) <= 64:
        raise PaymentValidationError("The idempotency key must be 8 to 64 characters.")

    employer = _get_active_employer(db, user_id)
    stored_key = f"{employer.id}:{key}"

    existing = db.scalar(select(Payment).where(Payment.idempotency_key == stored_key))
    if existing is not None:
        if existing.purpose != purpose or existing.payer_phone != phone:
            raise PaymentConflictError(
                "This idempotency key was already used for a different payment request."
            )
        return existing, False

    if purpose == INITIAL_PURPOSE:
        taken = db.scalar(
            select(Payment.id)
            .where(
                Payment.employer_profile_id == employer.id,
                Payment.purpose == INITIAL_PURPOSE,
                Payment.status.in_(("pending", "succeeded")),
            )
            .limit(1)
        )
        if taken is not None:
            raise PaymentConflictError(
                "The initial package has already been purchased or is awaiting payment."
            )
    else:
        pending = db.scalar(
            select(Payment.id)
            .where(
                Payment.employer_profile_id == employer.id,
                Payment.purpose == purpose,
                Payment.status == "pending",
            )
            .limit(1)
        )
        if pending is not None:
            raise PaymentConflictError(
                "A payment for this purchase is already awaiting confirmation."
            )

    settings = db.get(JobAdSettings, 1)
    if settings is None:
        raise PaymentConflictError("Job advertisement settings have not been initialized.")

    if purpose == INITIAL_PURPOSE:
        amount = settings.initial_package_price
        credits = settings.initial_package_credits
    else:
        amount = settings.additional_credit_price
        credits = 1

    payment = Payment(
        employer_profile_id=employer.id,
        initiated_by_user_id=user_id,
        purpose=purpose,
        provider=provider.name,
        provider_environment=provider.environment,
        idempotency_key=stored_key,
        amount=amount,
        currency_code=settings.currency_code,
        credits_to_grant=credits,
        payer_phone=phone,
        status="pending",
    )
    db.add(payment)
    db.flush()

    outbox_entry = PaymentInitiationOutbox(
        payment_id=payment.id,
        status="queued",
    )
    db.add(outbox_entry)
    db.flush()

    return payment, True


def get_employer_payment(db: Session, user_id: UUID, payment_id: UUID) -> Payment:
    """Retrieve a payment that belongs to an eligible user's employer profile."""
    require_phone_verified_account(db, user_id)

    payment = db.scalar(
        select(Payment)
        .join(EmployerProfile, EmployerProfile.id == Payment.employer_profile_id)
        .where(Payment.id == payment_id, EmployerProfile.user_id == user_id)
    )
    if payment is None:
        raise PaymentNotFoundError("Payment not found.")
    return payment
