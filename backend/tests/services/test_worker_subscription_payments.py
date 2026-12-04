from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.phone import normalize_kenyan_mobile
from app.database.session import engine
from app.models.identity import User
from app.models.worker_subscription import (
    WorkerSubscriptionPayment,
    WorkerSubscriptionPaymentOutbox,
    WorkerSubscriptionSettings,
)
from app.services.payment_providers import FakePaymentProvider
from app.services.worker_subscription_payments import (
    WorkerSubscriptionPaymentConflictError,
    WorkerSubscriptionPaymentNotFoundError,
    WorkerSubscriptionPaymentValidationError,
    get_worker_subscription_payment,
    initiate_worker_subscription_payment,
)

PHONE = "0712345678"


@pytest.fixture
def db_session() -> Generator[Session]:
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, autoflush=False, expire_on_commit=False)
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def create_test_user(
    db: Session,
    *,
    active: bool = True,
    verified: bool = True,
) -> User:
    unique_id = uuid4().hex[:12]
    user = User(
        full_name="Worker Subscription Payment Test",
        username=f"worker_payment_{unique_id}",
        username_key=f"worker_payment_{unique_id}",
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash="test-password-hash",
        account_status="active" if active else "suspended",
        phone_verified_at=datetime.now(UTC) if verified else None,
    )
    db.add(user)
    db.flush()
    return user


def start(
    db: Session,
    user: User,
    provider: FakePaymentProvider | None = None,
    *,
    key: str | None = None,
    phone: str = PHONE,
):
    return initiate_worker_subscription_payment(
        db,
        user.id,
        payer_phone=phone,
        idempotency_key=key if key is not None else f"key-{uuid4().hex}",
        provider=provider or FakePaymentProvider(),
    )


def get_outbox_entry(
    db: Session,
    payment_id,
) -> WorkerSubscriptionPaymentOutbox | None:
    return db.scalar(
        select(WorkerSubscriptionPaymentOutbox).where(
            WorkerSubscriptionPaymentOutbox.payment_id == payment_id
        )
    )


@pytest.mark.parametrize(
    "raw",
    [
        "0712345678",
        "0112345678",
        "254712345678",
        "+254712345678",
        " 0712 345-678 ",
    ],
)
def test_phone_normalization_accepts_kenyan_mobiles(raw: str) -> None:
    assert normalize_kenyan_mobile(raw).startswith("+254")
    assert len(normalize_kenyan_mobile(raw)) == 13


@pytest.mark.parametrize(
    "raw",
    ["07123", "+255712345678", "0212345678", "07123456789", "abc"],
)
def test_phone_normalization_rejects_invalid_numbers(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_kenyan_mobile(raw)


def test_initiation_queues_payment_without_provider_call_or_period_grant(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    provider = FakePaymentProvider()

    payment, created = start(db_session, user, provider)
    outbox = get_outbox_entry(db_session, payment.id)

    assert created is True
    assert payment.user_id == user.id
    assert payment.status == "pending"
    assert payment.amount == Decimal("50.00")
    assert payment.currency_code == "KES"
    assert payment.subscription_duration_days == 30
    assert payment.grace_period_days == 2
    assert payment.payer_phone == "+254712345678"
    assert payment.provider == "fake"
    assert payment.provider_reference is None
    assert payment.verified_at is None
    assert provider.requests == []

    assert outbox is not None
    assert outbox.status == "queued"
    assert outbox.attempt_count == 0
    assert outbox.claimed_at is None

    assert (
        db_session.scalar(
            select(WorkerSubscriptionPayment.id).where(WorkerSubscriptionPayment.user_id == user.id)
        )
        == payment.id
    )


def test_initiation_snapshots_current_subscription_settings(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None

    settings.subscription_price = Decimal("75.50")
    settings.subscription_duration_days = 45
    settings.grace_period_days = 5
    db_session.flush()

    payment, _ = start(db_session, user)

    assert payment.amount == Decimal("75.50")
    assert payment.subscription_duration_days == 45
    assert payment.grace_period_days == 5


def test_idempotent_replay_returns_original_payment_and_outbox(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    provider = FakePaymentProvider()

    first, created_first = start(
        db_session,
        user,
        provider,
        key="replay-key-1",
    )
    second, created_second = start(
        db_session,
        user,
        provider,
        key="replay-key-1",
    )

    outboxes = db_session.scalars(
        select(WorkerSubscriptionPaymentOutbox).where(
            WorkerSubscriptionPaymentOutbox.payment_id == first.id
        )
    ).all()

    assert created_first is True
    assert created_second is False
    assert second.id == first.id
    assert len(outboxes) == 1
    assert provider.requests == []


def test_idempotency_key_cannot_be_reused_with_different_phone(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    start(db_session, user, key="shared-key-1")

    with pytest.raises(
        WorkerSubscriptionPaymentConflictError,
        match="different payment request",
    ):
        start(
            db_session,
            user,
            key="shared-key-1",
            phone="0112345678",
        )


def test_idempotency_keys_are_scoped_per_user(db_session: Session) -> None:
    first_user = create_test_user(db_session)
    second_user = create_test_user(db_session)

    first, _ = start(db_session, first_user, key="same-key-1")
    second, created = start(db_session, second_user, key="same-key-1")

    assert created is True
    assert second.id != first.id
    assert get_outbox_entry(db_session, first.id) is not None
    assert get_outbox_entry(db_session, second.id) is not None


def test_second_pending_payment_for_same_user_is_rejected(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    start(db_session, user)

    with pytest.raises(
        WorkerSubscriptionPaymentConflictError,
        match="already awaiting confirmation",
    ):
        start(db_session, user)


def test_failed_payment_allows_new_payment(db_session: Session) -> None:
    user = create_test_user(db_session)
    first, _ = start(db_session, user)
    first.status = "failed"
    db_session.flush()

    second, created = start(db_session, user)

    assert created is True
    assert second.id != first.id
    assert second.status == "pending"


def test_provider_failure_configuration_does_not_affect_queued_payment(
    db_session: Session,
) -> None:
    user = create_test_user(db_session)
    provider = FakePaymentProvider(fail=True)

    payment, created = start(db_session, user, provider)

    assert created is True
    assert payment.status == "pending"
    assert payment.provider_reference is None
    assert get_outbox_entry(db_session, payment.id).status == "queued"
    assert provider.requests == []


def test_unverified_account_cannot_start_payment(db_session: Session) -> None:
    user = create_test_user(db_session, verified=False)

    with pytest.raises(
        WorkerSubscriptionPaymentValidationError,
        match="Verify your phone",
    ):
        start(db_session, user)


def test_inactive_account_cannot_start_payment(db_session: Session) -> None:
    user = create_test_user(db_session, active=False)

    with pytest.raises(
        WorkerSubscriptionPaymentValidationError,
        match="active account",
    ):
        start(db_session, user)


def test_user_can_read_only_own_payment(db_session: Session) -> None:
    owner = create_test_user(db_session)
    other = create_test_user(db_session)
    payment, _ = start(db_session, owner)

    assert get_worker_subscription_payment(db_session, owner.id, payment.id).id == payment.id

    with pytest.raises(WorkerSubscriptionPaymentNotFoundError):
        get_worker_subscription_payment(db_session, other.id, payment.id)


@pytest.mark.parametrize("key", ["", "short", "x" * 65])
def test_idempotency_key_length_is_enforced(
    db_session: Session,
    key: str,
) -> None:
    user = create_test_user(db_session)

    with pytest.raises(
        WorkerSubscriptionPaymentValidationError,
        match="idempotency key",
    ):
        start(db_session, user, key=key)
