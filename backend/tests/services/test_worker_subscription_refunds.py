from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import engine
from app.models.identity import User, UserRole
from app.models.worker_subscription import (
    WorkerSubscriptionPayment,
    WorkerSubscriptionPeriod,
)
from app.models.worker_subscription_refund import WorkerSubscriptionRefund
from app.services.payment_providers import FakePaymentProvider
from app.services.worker_subscription_callbacks import (
    grant_verified_worker_subscription,
)
from app.services.worker_subscription_payments import (
    initiate_worker_subscription_payment,
)
from app.services.worker_subscription_refunds import (
    WorkerSubscriptionRefundConflictError,
    WorkerSubscriptionRefundValidationError,
    cancel_worker_subscription_refund,
    confirm_worker_subscription_refund_payout,
    create_worker_subscription_refund,
)


@pytest.fixture
def db_session() -> Generator[Session]:
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(
            bind=connection,
            autoflush=False,
            expire_on_commit=False,
        )
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def create_test_user(
    db: Session,
    *,
    roles: tuple[str, ...] = (),
) -> User:
    unique_id = uuid4().hex[:12]
    user = User(
        full_name="Worker Refund Test User",
        username=f"worker_refund_{unique_id}",
        username_key=f"worker_refund_{unique_id}",
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash="test-password-hash",
        account_status="active",
        phone_verified_at=datetime.now(UTC),
    )
    user.roles.extend(UserRole(role=role) for role in roles)
    db.add(user)
    db.flush()
    return user


def create_subscription_period(
    db: Session,
    user: User,
    *,
    starts_at: datetime,
) -> tuple[WorkerSubscriptionPayment, WorkerSubscriptionPeriod]:
    provider = FakePaymentProvider()
    payment, created = initiate_worker_subscription_payment(
        db,
        user.id,
        payer_phone="0712345678",
        idempotency_key=f"worker-refund-{uuid4().hex}",
        provider=provider,
    )
    assert created is True

    receipt = f"REFUND{uuid4().hex[:16].upper()}"
    granted = grant_verified_worker_subscription(
        db,
        payment,
        receipt,
        starts_at,
    )
    assert granted is True

    period = db.scalar(
        select(WorkerSubscriptionPeriod).where(WorkerSubscriptionPeriod.payment_id == payment.id)
    )
    assert period is not None
    return payment, period


def test_create_refund_records_full_payment_snapshot(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    starts_at = datetime.now(UTC) + timedelta(days=3)
    payment, period = create_subscription_period(
        db_session,
        worker,
        starts_at=starts_at,
    )

    refund = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="Worker requested cancellation before the period starts.",
        now=datetime.now(UTC),
    )

    assert refund.period_id == period.id
    assert refund.payment_id == payment.id
    assert refund.user_id == worker.id
    assert refund.amount == payment.amount
    assert refund.currency_code == payment.currency_code
    assert refund.reason == ("Worker requested cancellation before the period starts.")
    assert refund.status == "pending"
    assert refund.initiated_by_user_id == admin.id
    assert refund.payout_reference is None
    assert refund.paid_out_at is None


def test_create_refund_rejects_non_admin_actor(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    worker = create_test_user(db_session)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=datetime.now(UTC) + timedelta(days=3),
    )

    with pytest.raises(
        WorkerSubscriptionRefundValidationError,
        match="administrator role",
    ):
        create_worker_subscription_refund(
            db_session,
            admin_user_id=user.id,
            period_id=period.id,
            reason="Requested refund.",
        )


def test_create_refund_rejects_older_future_period(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    now = datetime.now(UTC)

    _, earlier_period = create_subscription_period(
        db_session,
        worker,
        starts_at=now + timedelta(days=3),
    )
    create_subscription_period(
        db_session,
        worker,
        starts_at=now + timedelta(days=10),
    )

    with pytest.raises(
        WorkerSubscriptionRefundConflictError,
        match="latest subscription period",
    ):
        create_worker_subscription_refund(
            db_session,
            admin_user_id=admin.id,
            period_id=earlier_period.id,
            reason="Requested refund.",
            now=now,
        )


def test_create_refund_rejects_period_that_has_started(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    now = datetime.now(UTC)

    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=now - timedelta(seconds=1),
    )

    with pytest.raises(
        WorkerSubscriptionRefundConflictError,
        match="has not started",
    ):
        create_worker_subscription_refund(
            db_session,
            admin_user_id=admin.id,
            period_id=period.id,
            reason="Requested refund.",
            now=now,
        )


def test_create_refund_rejects_payment_not_succeeded(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    payment, period = create_subscription_period(
        db_session,
        worker,
        starts_at=datetime.now(UTC) + timedelta(days=3),
    )

    payment.status = "failed"
    db_session.flush()

    with pytest.raises(
        WorkerSubscriptionRefundConflictError,
        match="successfully verified",
    ):
        create_worker_subscription_refund(
            db_session,
            admin_user_id=admin.id,
            period_id=period.id,
            reason="Requested refund.",
        )


def test_duplicate_refund_creation_is_rejected(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=datetime.now(UTC) + timedelta(days=3),
    )

    first = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="First refund request.",
    )
    assert first.status == "pending"

    with pytest.raises(
        WorkerSubscriptionRefundConflictError,
        match="already exists",
    ):
        create_worker_subscription_refund(
            db_session,
            admin_user_id=admin.id,
            period_id=period.id,
            reason="Duplicate refund request.",
        )


def test_confirm_payout_records_reference_actor_and_timestamp(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=datetime.now(UTC) + timedelta(days=3),
    )
    refund = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="Unused future period.",
    )
    paid_out_at = datetime.now(UTC) + timedelta(minutes=1)

    result = confirm_worker_subscription_refund_payout(
        db_session,
        admin_user_id=admin.id,
        refund_id=refund.id,
        payout_reference=" MPESA-REFUND-123 ",
        now=paid_out_at,
    )

    assert result.status == "paid_out"
    assert result.payout_reference == "MPESA-REFUND-123"
    assert result.paid_out_at == paid_out_at
    assert result.paid_out_by_user_id == admin.id
    assert result.cancellation_reason is None


def test_cancel_pending_refund_records_reason_and_actor(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    now = datetime.now(UTC)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=now + timedelta(days=3),
    )
    refund = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="Unused future period.",
        now=now,
    )
    cancelled_at = now + timedelta(minutes=1)

    result = cancel_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        refund_id=refund.id,
        cancellation_reason="Payout request was withdrawn.",
        now=cancelled_at,
    )

    assert result.status == "cancelled"
    assert result.cancellation_reason == "Payout request was withdrawn."
    assert result.cancelled_at == cancelled_at
    assert result.cancelled_by_user_id == admin.id
    assert result.payout_reference is None
    assert result.paid_out_at is None


def test_pending_refund_cannot_be_cancelled_after_period_starts(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    starts_at = datetime.now(UTC) + timedelta(days=3)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=starts_at,
    )
    refund = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="Unused future period.",
        now=starts_at - timedelta(days=1),
    )

    with pytest.raises(
        WorkerSubscriptionRefundConflictError,
        match="cannot be cancelled",
    ):
        cancel_worker_subscription_refund(
            db_session,
            admin_user_id=admin.id,
            refund_id=refund.id,
            cancellation_reason="Attempted cancellation after start.",
            now=starts_at + timedelta(seconds=1),
        )


def test_paid_out_refund_cannot_be_cancelled_or_paid_out_again(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=datetime.now(UTC) + timedelta(days=3),
    )
    refund = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="Unused future period.",
    )

    confirm_worker_subscription_refund_payout(
        db_session,
        admin_user_id=admin.id,
        refund_id=refund.id,
        payout_reference="MPESA-REFUND-456",
    )

    with pytest.raises(WorkerSubscriptionRefundConflictError):
        confirm_worker_subscription_refund_payout(
            db_session,
            admin_user_id=admin.id,
            refund_id=refund.id,
            payout_reference="MPESA-REFUND-789",
        )

    with pytest.raises(WorkerSubscriptionRefundConflictError):
        cancel_worker_subscription_refund(
            db_session,
            admin_user_id=admin.id,
            refund_id=refund.id,
            cancellation_reason="Too late.",
        )


def test_refund_history_is_retained_after_cancellation(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))
    worker = create_test_user(db_session)
    _, period = create_subscription_period(
        db_session,
        worker,
        starts_at=datetime.now(UTC) + timedelta(days=3),
    )
    refund = create_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        period_id=period.id,
        reason="Unused future period.",
    )

    cancel_worker_subscription_refund(
        db_session,
        admin_user_id=admin.id,
        refund_id=refund.id,
        cancellation_reason="Worker withdrew the request.",
    )

    stored_refund = db_session.get(WorkerSubscriptionRefund, refund.id)
    stored_period = db_session.get(WorkerSubscriptionPeriod, period.id)

    assert stored_refund is not None
    assert stored_refund.status == "cancelled"
    assert stored_period is not None
    assert stored_period.payment_id == refund.payment_id

    payment = db_session.get(WorkerSubscriptionPayment, refund.payment_id)
    assert payment is not None
    assert payment.status == "succeeded"
