from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.dependencies.authorization import AdminUser
from app.api.dependencies.database import DatabaseSession
from app.core.errors import AppError
from app.models.identity import User
from app.models.worker_subscription import (
    WorkerSubscriptionPayment,
    WorkerSubscriptionPeriod,
)
from app.models.worker_subscription_refund import WorkerSubscriptionRefund
from app.schemas.worker_subscription_refunds import (
    RefundStatus,
    WorkerSubscriptionRefundCancellation,
    WorkerSubscriptionRefundCreate,
    WorkerSubscriptionRefundPayout,
    WorkerSubscriptionRefundRead,
)
from app.services.worker_subscription_refunds import (
    WorkerSubscriptionRefundConflictError,
    WorkerSubscriptionRefundNotFoundError,
    WorkerSubscriptionRefundValidationError,
    cancel_worker_subscription_refund,
    confirm_worker_subscription_refund_payout,
    create_worker_subscription_refund,
)

router = APIRouter()


def _refund_read_statement():
    return (
        select(
            WorkerSubscriptionRefund,
            User,
            WorkerSubscriptionPeriod,
            WorkerSubscriptionPayment,
        )
        .join(
            User,
            User.id == WorkerSubscriptionRefund.user_id,
        )
        .join(
            WorkerSubscriptionPeriod,
            WorkerSubscriptionPeriod.id == WorkerSubscriptionRefund.period_id,
        )
        .join(
            WorkerSubscriptionPayment,
            WorkerSubscriptionPayment.id == WorkerSubscriptionRefund.payment_id,
        )
    )


def _to_refund_read(row) -> WorkerSubscriptionRefundRead:
    refund, worker, period, payment = row

    return WorkerSubscriptionRefundRead(
        id=refund.id,
        period_id=refund.period_id,
        payment_id=refund.payment_id,
        user_id=refund.user_id,
        worker_full_name=worker.full_name,
        worker_username=worker.username,
        period_starts_at=period.starts_at,
        period_ends_at=period.ends_at,
        period_grace_period_days=period.grace_period_days,
        payment_provider=payment.provider,
        payment_environment=payment.provider_environment,
        payment_provider_reference=payment.provider_reference,
        amount=refund.amount,
        currency_code=refund.currency_code,
        reason=refund.reason,
        status=refund.status,
        initiated_by_user_id=refund.initiated_by_user_id,
        payout_reference=refund.payout_reference,
        paid_out_at=refund.paid_out_at,
        paid_out_by_user_id=refund.paid_out_by_user_id,
        cancellation_reason=refund.cancellation_reason,
        cancelled_at=refund.cancelled_at,
        cancelled_by_user_id=refund.cancelled_by_user_id,
        created_at=refund.created_at,
        updated_at=refund.updated_at,
    )


def _get_refund_read(
    db: DatabaseSession,
    refund_id: UUID,
) -> WorkerSubscriptionRefundRead:
    row = db.execute(
        _refund_read_statement().where(WorkerSubscriptionRefund.id == refund_id)
    ).one_or_none()

    if row is None:
        raise AppError(
            status_code=404,
            code="WORKER_SUBSCRIPTION_REFUND_NOT_FOUND",
            message="The worker subscription refund was not found.",
        )

    return _to_refund_read(row)


def _run_refund_write[T](
    db: DatabaseSession,
    operation: Callable[[], WorkerSubscriptionRefund],
) -> WorkerSubscriptionRefund:
    try:
        refund = operation()
        db.commit()
        return refund
    except WorkerSubscriptionRefundNotFoundError as exc:
        db.rollback()
        raise AppError(
            status_code=404,
            code="WORKER_SUBSCRIPTION_REFUND_NOT_FOUND",
            message=str(exc),
        ) from exc
    except WorkerSubscriptionRefundValidationError as exc:
        db.rollback()
        raise AppError(
            status_code=422,
            code="INVALID_WORKER_SUBSCRIPTION_REFUND",
            message=str(exc),
        ) from exc
    except WorkerSubscriptionRefundConflictError as exc:
        db.rollback()
        raise AppError(
            status_code=409,
            code="WORKER_SUBSCRIPTION_REFUND_CONFLICT",
            message=str(exc),
        ) from exc
    except IntegrityError as exc:
        db.rollback()
        raise AppError(
            status_code=409,
            code="WORKER_SUBSCRIPTION_REFUND_CONFLICT",
            message="The refund operation conflicts with existing records.",
        ) from exc
    except Exception:
        db.rollback()
        raise


@router.get(
    "",
    response_model=list[WorkerSubscriptionRefundRead],
    summary="List worker subscription refunds",
)
def list_worker_subscription_refunds(
    _: AdminUser,
    db: DatabaseSession,
    refund_status: Annotated[RefundStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[WorkerSubscriptionRefundRead]:
    statement = _refund_read_statement()

    if refund_status is not None:
        statement = statement.where(WorkerSubscriptionRefund.status == refund_status)

    statement = (
        statement.order_by(
            WorkerSubscriptionRefund.created_at.desc(),
            WorkerSubscriptionRefund.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    return [_to_refund_read(row) for row in db.execute(statement).all()]


@router.get(
    "/{refund_id}",
    response_model=WorkerSubscriptionRefundRead,
    summary="Get worker subscription refund details",
)
def get_worker_subscription_refund(
    refund_id: UUID,
    _: AdminUser,
    db: DatabaseSession,
) -> WorkerSubscriptionRefundRead:
    return _get_refund_read(db, refund_id)


@router.post(
    "",
    response_model=WorkerSubscriptionRefundRead,
    status_code=status.HTTP_201_CREATED,
    summary="Initiate a worker subscription refund",
)
def admin_create_worker_subscription_refund(
    payload: WorkerSubscriptionRefundCreate,
    admin: AdminUser,
    db: DatabaseSession,
) -> WorkerSubscriptionRefundRead:
    refund = _run_refund_write(
        db,
        lambda: create_worker_subscription_refund(
            db,
            admin_user_id=admin.id,
            period_id=payload.period_id,
            reason=payload.reason,
        ),
    )
    return _get_refund_read(db, refund.id)


@router.post(
    "/{refund_id}/payout",
    response_model=WorkerSubscriptionRefundRead,
    summary="Record a completed manual refund payout",
)
def admin_confirm_worker_subscription_refund_payout(
    refund_id: UUID,
    payload: WorkerSubscriptionRefundPayout,
    admin: AdminUser,
    db: DatabaseSession,
) -> WorkerSubscriptionRefundRead:
    refund = _run_refund_write(
        db,
        lambda: confirm_worker_subscription_refund_payout(
            db,
            admin_user_id=admin.id,
            refund_id=refund_id,
            payout_reference=payload.payout_reference,
        ),
    )
    return _get_refund_read(db, refund.id)


@router.post(
    "/{refund_id}/cancellation",
    response_model=WorkerSubscriptionRefundRead,
    summary="Cancel a pending worker subscription refund",
)
def admin_cancel_worker_subscription_refund(
    refund_id: UUID,
    payload: WorkerSubscriptionRefundCancellation,
    admin: AdminUser,
    db: DatabaseSession,
) -> WorkerSubscriptionRefundRead:
    refund = _run_refund_write(
        db,
        lambda: cancel_worker_subscription_refund(
            db,
            admin_user_id=admin.id,
            refund_id=refund_id,
            cancellation_reason=payload.cancellation_reason,
        ),
    )
    return _get_refund_read(db, refund.id)
