"""Administer auditable refunds for unused worker subscription periods."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import User, UserRole
from app.models.worker_subscription import (
    WorkerSubscriptionPayment,
    WorkerSubscriptionPeriod,
)
from app.models.worker_subscription_refund import WorkerSubscriptionRefund


class WorkerSubscriptionRefundError(Exception):
    """Base class for worker subscription refund failures."""


class WorkerSubscriptionRefundValidationError(WorkerSubscriptionRefundError):
    """Raised when a refund operation contains invalid input or actor."""


class WorkerSubscriptionRefundNotFoundError(WorkerSubscriptionRefundError):
    """Raised when the requested refund or subscription period does not exist."""


class WorkerSubscriptionRefundConflictError(WorkerSubscriptionRefundError):
    """Raised when a refund operation conflicts with the subscription lifecycle."""


def _current_time(value: datetime | None) -> datetime:
    current = value or datetime.now(UTC)

    if current.tzinfo is None or current.utcoffset() is None:
        raise WorkerSubscriptionRefundValidationError(
            "Refund operation timestamps must include a timezone."
        )

    return current


def _validate_admin_actor(db: Session, actor_id: UUID | None) -> None:
    """Require and lock the administrator role belonging to the recorded actor."""
    if actor_id is None:
        raise WorkerSubscriptionRefundValidationError("An administrator actor is required.")

    role_id = db.scalar(
        select(UserRole.id)
        .where(
            UserRole.user_id == actor_id,
            UserRole.role == "admin",
        )
        .with_for_update()
        .limit(1)
    )

    if role_id is None:
        raise WorkerSubscriptionRefundValidationError(
            "The recorded actor does not have the administrator role."
        )


def _lock_worker(db: Session, user_id: UUID) -> None:
    """Lock the worker account before subscription/payment rows."""
    worker = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if worker is None:
        raise WorkerSubscriptionRefundNotFoundError(
            "The worker account for this subscription period was not found."
        )


def _validate_reason(reason: str) -> str:
    if not isinstance(reason, str):
        raise WorkerSubscriptionRefundValidationError("A refund reason is required.")

    normalized = reason.strip()

    if not normalized:
        raise WorkerSubscriptionRefundValidationError("A refund reason is required.")

    if len(normalized) > 2000:
        raise WorkerSubscriptionRefundValidationError(
            "The refund reason must not exceed 2,000 characters."
        )

    return normalized


def _lock_latest_period(
    db: Session,
    *,
    user_id: UUID,
    period_id: UUID,
) -> WorkerSubscriptionPeriod:
    """Lock and return the worker's latest period, rejecting older periods."""
    latest_period = db.scalar(
        select(WorkerSubscriptionPeriod)
        .where(WorkerSubscriptionPeriod.user_id == user_id)
        .order_by(
            WorkerSubscriptionPeriod.starts_at.desc(),
            WorkerSubscriptionPeriod.id.desc(),
        )
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if latest_period is None:
        raise WorkerSubscriptionRefundNotFoundError("No worker subscription period was found.")

    if latest_period.id != period_id:
        raise WorkerSubscriptionRefundConflictError(
            "Only the worker's latest subscription period can be refunded."
        )

    return latest_period


def create_worker_subscription_refund(
    db: Session,
    *,
    admin_user_id: UUID,
    period_id: UUID,
    reason: str,
    now: datetime | None = None,
) -> WorkerSubscriptionRefund:
    """Create a pending full refund for the latest unused future period.

    A pending refund immediately removes the period from entitlement checks.
    The caller is responsible for committing or rolling back the transaction.
    """
    current_time = _current_time(now)
    normalized_reason = _validate_reason(reason)
    _validate_admin_actor(db, admin_user_id)

    worker_id = db.scalar(
        select(WorkerSubscriptionPeriod.user_id).where(WorkerSubscriptionPeriod.id == period_id)
    )

    if worker_id is None:
        raise WorkerSubscriptionRefundNotFoundError("The worker subscription period was not found.")

    # Match callback processing: lock the worker before period/payment rows.
    _lock_worker(db, worker_id)

    period = _lock_latest_period(
        db,
        user_id=worker_id,
        period_id=period_id,
    )

    if period.starts_at <= current_time:
        raise WorkerSubscriptionRefundConflictError(
            "Only an unused subscription period that has not started can be refunded."
        )

    existing_refund = db.scalar(
        select(WorkerSubscriptionRefund.id)
        .where(WorkerSubscriptionRefund.period_id == period.id)
        .with_for_update()
    )

    if existing_refund is not None:
        raise WorkerSubscriptionRefundConflictError(
            "A refund record already exists for this subscription period."
        )

    payment = db.scalar(
        select(WorkerSubscriptionPayment)
        .where(
            WorkerSubscriptionPayment.id == period.payment_id,
            WorkerSubscriptionPayment.user_id == worker_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if payment is None:
        raise WorkerSubscriptionRefundNotFoundError(
            "The payment for this subscription period was not found."
        )

    if payment.status != "succeeded" or payment.verified_at is None:
        raise WorkerSubscriptionRefundConflictError(
            "Only a successfully verified subscription payment can be refunded."
        )

    refund = WorkerSubscriptionRefund(
        period_id=period.id,
        payment_id=payment.id,
        user_id=worker_id,
        amount=payment.amount,
        currency_code=payment.currency_code,
        reason=normalized_reason,
        status="pending",
        initiated_by_user_id=admin_user_id,
    )
    db.add(refund)
    db.flush()

    return refund


def _lock_refund_context(
    db: Session,
    refund_id: UUID,
) -> tuple[WorkerSubscriptionRefund, WorkerSubscriptionPeriod]:
    """Lock the worker first, then the refund and its immutable period."""
    context = db.execute(
        select(
            WorkerSubscriptionRefund.user_id,
            WorkerSubscriptionRefund.period_id,
        ).where(WorkerSubscriptionRefund.id == refund_id)
    ).one_or_none()

    if context is None:
        raise WorkerSubscriptionRefundNotFoundError("The worker subscription refund was not found.")

    worker_id, period_id = context
    _lock_worker(db, worker_id)

    refund = db.scalar(
        select(WorkerSubscriptionRefund)
        .where(WorkerSubscriptionRefund.id == refund_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if refund is None:
        raise WorkerSubscriptionRefundNotFoundError("The worker subscription refund was not found.")

    period = db.scalar(
        select(WorkerSubscriptionPeriod)
        .where(
            WorkerSubscriptionPeriod.id == period_id,
            WorkerSubscriptionPeriod.user_id == worker_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if period is None:
        raise WorkerSubscriptionRefundNotFoundError(
            "The subscription period for this refund was not found."
        )

    return refund, period


def confirm_worker_subscription_refund_payout(
    db: Session,
    *,
    admin_user_id: UUID,
    refund_id: UUID,
    payout_reference: str,
    now: datetime | None = None,
) -> WorkerSubscriptionRefund:
    """Record confirmation of a manually completed full payout."""
    current_time = _current_time(now)
    _validate_admin_actor(db, admin_user_id)

    if not isinstance(payout_reference, str):
        raise WorkerSubscriptionRefundValidationError("A payout reference is required.")

    normalized_reference = payout_reference.strip()

    if not normalized_reference:
        raise WorkerSubscriptionRefundValidationError("A payout reference is required.")

    if len(normalized_reference) > 160:
        raise WorkerSubscriptionRefundValidationError(
            "The payout reference must not exceed 160 characters."
        )

    refund, _ = _lock_refund_context(db, refund_id)

    if refund.status != "pending":
        raise WorkerSubscriptionRefundConflictError(
            "Only a pending refund can be marked as paid out."
        )

    refund.status = "paid_out"
    refund.payout_reference = normalized_reference
    refund.paid_out_at = current_time
    refund.paid_out_by_user_id = admin_user_id
    db.flush()

    return refund


def cancel_worker_subscription_refund(
    db: Session,
    *,
    admin_user_id: UUID,
    refund_id: UUID,
    cancellation_reason: str,
    now: datetime | None = None,
) -> WorkerSubscriptionRefund:
    """Cancel a pending refund before the subscription period starts.

    Cancellation restores normal entitlement evaluation only while the period
    is still unused and future. A pending refund cannot be cancelled after its
    period starts; it must be resolved by recording the payout.
    """
    current_time = _current_time(now)
    normalized_reason = _validate_reason(cancellation_reason)
    _validate_admin_actor(db, admin_user_id)

    refund, period = _lock_refund_context(db, refund_id)

    if refund.status != "pending":
        raise WorkerSubscriptionRefundConflictError("Only a pending refund can be cancelled.")

    if period.starts_at <= current_time:
        raise WorkerSubscriptionRefundConflictError(
            "A pending refund cannot be cancelled after its subscription period starts."
        )

    refund.status = "cancelled"
    refund.cancellation_reason = normalized_reason
    refund.cancelled_at = current_time
    refund.cancelled_by_user_id = admin_user_id
    db.flush()

    return refund
