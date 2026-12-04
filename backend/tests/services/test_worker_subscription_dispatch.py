from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import engine
from app.models.identity import User
from app.models.worker_subscription import (
    WorkerSubscriptionCallbackInbox,
    WorkerSubscriptionPayment,
    WorkerSubscriptionPaymentOutbox,
)
from app.services.payment_providers import FakePaymentProvider, StkPushResult
from app.services.worker_subscription_dispatch import (
    build_worker_subscription_stk_push_request,
    claim_next_worker_subscription_payment,
    mark_expired_worker_subscription_claims_uncertain,
    record_worker_subscription_submission_success,
    record_worker_subscription_submission_uncertain,
)
from app.services.worker_subscription_payments import (
    initiate_worker_subscription_payment,
)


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


def create_pending_payment(db: Session) -> WorkerSubscriptionPayment:
    unique_id = uuid4().hex[:12]
    user = User(
        full_name="Worker Dispatch Test User",
        username=f"worker_dispatch_{unique_id}",
        username_key=f"worker_dispatch_{unique_id}",
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash="test-password-hash",
        account_status="active",
        phone_verified_at=datetime.now(UTC),
    )
    db.add(user)
    db.flush()

    payment, created = initiate_worker_subscription_payment(
        db,
        user.id,
        payer_phone="0712345678",
        idempotency_key=f"dispatch-{uuid4().hex}",
        provider=FakePaymentProvider(),
    )
    assert created is True
    return payment


def get_outbox(
    db: Session,
    payment_id,
) -> WorkerSubscriptionPaymentOutbox | None:
    return db.scalar(
        select(WorkerSubscriptionPaymentOutbox).where(
            WorkerSubscriptionPaymentOutbox.payment_id == payment_id
        )
    )


def test_claim_queues_worker_payment_for_provider_submission(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    provider = FakePaymentProvider()

    claim = claim_next_worker_subscription_payment(db_session, provider)
    outbox = get_outbox(db_session, payment.id)

    assert claim is not None
    assert claim.payment_id == payment.id
    assert claim.provider == "fake"
    assert outbox is not None
    assert outbox.status == "processing"
    assert outbox.attempt_count == 1
    assert outbox.claimed_at == claim.claimed_at
    assert payment.status == "pending"
    assert provider.requests == []


def test_build_request_uses_worker_subscription_payment_snapshot(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )

    assert claim is not None
    request = build_worker_subscription_stk_push_request(claim)

    assert request.amount == payment.amount
    assert request.currency_code == payment.currency_code
    assert request.payer_phone == payment.payer_phone
    assert request.reference == str(payment.id)
    assert request.description == "MafundiPro worker subscription"


def test_successful_submission_saves_references_and_submitted_state(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )
    assert claim is not None

    result = StkPushResult(
        checkout_request_id="  worker-checkout-test  ",
        merchant_request_id="  worker-merchant-test  ",
    )
    recorded = record_worker_subscription_submission_success(
        db_session,
        claim,
        result,
    )
    outbox = get_outbox(db_session, payment.id)

    assert recorded is True
    assert payment.status == "pending"
    assert payment.provider_reference == "worker-checkout-test"
    assert payment.provider_metadata["merchant_request_id"] == "worker-merchant-test"
    assert outbox is not None
    assert outbox.status == "submitted"
    assert outbox.claimed_at is None
    assert outbox.last_error is None


@pytest.mark.parametrize("checkout_id", [" ", "\t", "\n"])
def test_submission_rejects_blank_checkout_reference(
    db_session: Session,
    checkout_id: str,
) -> None:
    payment = create_pending_payment(db_session)
    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )
    assert claim is not None

    with pytest.raises(ValueError, match="checkout reference"):
        record_worker_subscription_submission_success(
            db_session,
            claim,
            StkPushResult(checkout_request_id=checkout_id),
        )

    outbox = get_outbox(db_session, payment.id)
    assert payment.provider_reference is None
    assert outbox is not None
    assert outbox.status == "processing"


@pytest.mark.parametrize("merchant_id", [" ", "\t", "\n"])
def test_submission_rejects_blank_merchant_reference(
    db_session: Session,
    merchant_id: str,
) -> None:
    payment = create_pending_payment(db_session)
    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )
    assert claim is not None

    with pytest.raises(ValueError, match="merchant reference"):
        record_worker_subscription_submission_success(
            db_session,
            claim,
            StkPushResult(
                checkout_request_id="valid-worker-checkout",
                merchant_request_id=merchant_id,
            ),
        )

    outbox = get_outbox(db_session, payment.id)
    assert payment.provider_reference is None
    assert outbox is not None
    assert outbox.status == "processing"


def test_successful_submission_wakes_matching_early_callbacks(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )
    assert claim is not None

    checkout_id = "worker-checkout-early-callback"
    now = datetime.now(UTC)

    unmatched = WorkerSubscriptionCallbackInbox(
        payment_id=None,
        provider=payment.provider,
        provider_environment=payment.provider_environment,
        provider_reference=checkout_id,
        callback_data={"result_code": 0, "amount": "50.0", "receipt": "WORKER123"},
        status="unmatched",
        attempt_count=0,
        available_at=now + timedelta(hours=1),
        received_at=now,
    )
    processed = WorkerSubscriptionCallbackInbox(
        payment_id=None,
        provider=payment.provider,
        provider_environment=payment.provider_environment,
        provider_reference="worker-checkout-already-processed",
        callback_data={"result_code": 0, "amount": "50.0", "receipt": "WORKER124"},
        status="processed",
        attempt_count=1,
        available_at=now + timedelta(hours=1),
        received_at=now,
        processed_at=now,
    )
    db_session.add_all([unmatched, processed])
    db_session.flush()

    result = StkPushResult(checkout_request_id=checkout_id)
    assert (
        record_worker_subscription_submission_success(
            db_session,
            claim,
            result,
        )
        is True
    )

    db_session.flush()
    db_session.refresh(unmatched)
    db_session.refresh(processed)

    assert unmatched.payment_id == payment.id
    assert unmatched.status == "received"
    assert unmatched.available_at <= datetime.now(UTC)
    assert unmatched.last_error is None

    assert processed.payment_id is None
    assert processed.status == "processed"
    assert processed.processed_at == now


def test_ambiguous_submission_becomes_uncertain_without_leaking_error(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )
    assert claim is not None

    error = RuntimeError("Sensitive provider response for +254712345678")
    recorded = record_worker_subscription_submission_uncertain(
        db_session,
        claim,
        error,
    )
    outbox = get_outbox(db_session, payment.id)

    assert recorded is True
    assert payment.status == "pending"
    assert payment.provider_reference is None
    assert outbox is not None
    assert outbox.status == "uncertain"
    assert outbox.claimed_at is None
    assert "RuntimeError" in outbox.last_error
    assert "+254712345678" not in outbox.last_error
    assert "Sensitive provider response" not in outbox.last_error


def test_expired_processing_claim_becomes_uncertain_not_queued(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    outbox = get_outbox(db_session, payment.id)
    assert outbox is not None

    outbox.status = "processing"
    outbox.claimed_at = datetime.now(UTC) - timedelta(minutes=10)
    db_session.flush()

    count = mark_expired_worker_subscription_claims_uncertain(
        db_session,
        lease_duration=timedelta(minutes=5),
    )

    assert count == 1
    assert outbox.status == "uncertain"
    assert outbox.claimed_at is None
    assert "requires investigation" in outbox.last_error
    assert payment.status == "pending"


def test_claim_with_wrong_provider_leaves_entry_queued(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    provider = FakePaymentProvider()
    provider.name = "different-provider"

    claim = claim_next_worker_subscription_payment(db_session, provider)
    outbox = get_outbox(db_session, payment.id)

    assert claim is None
    assert outbox is not None
    assert outbox.status == "queued"
    assert outbox.claimed_at is None
    assert outbox.last_error is None
    assert payment.status == "pending"


def test_claim_with_wrong_environment_leaves_entry_queued(
    db_session: Session,
) -> None:
    payment = create_pending_payment(db_session)
    provider = FakePaymentProvider()
    provider.environment = "production"

    claim = claim_next_worker_subscription_payment(db_session, provider)
    outbox = get_outbox(db_session, payment.id)

    assert claim is None
    assert outbox is not None
    assert outbox.status == "queued"
    assert outbox.claimed_at is None
    assert outbox.last_error is None
    assert payment.status == "pending"


def test_claim_skips_invalid_entry_and_claims_next_valid_payment(
    db_session: Session,
) -> None:
    invalid_payment = create_pending_payment(db_session)
    valid_payment = create_pending_payment(db_session)

    invalid_outbox = get_outbox(db_session, invalid_payment.id)
    valid_outbox = get_outbox(db_session, valid_payment.id)
    assert invalid_outbox is not None
    assert valid_outbox is not None

    now = datetime.now(UTC)
    invalid_outbox.available_at = now - timedelta(minutes=2)
    valid_outbox.available_at = now - timedelta(minutes=1)
    invalid_payment.provider_reference = "existing-worker-checkout"
    db_session.flush()

    claim = claim_next_worker_subscription_payment(
        db_session,
        FakePaymentProvider(),
    )

    assert claim is not None
    assert claim.payment_id == valid_payment.id
    assert invalid_outbox.status == "uncertain"
    assert invalid_outbox.claimed_at is None
    assert valid_outbox.status == "processing"
    assert valid_outbox.attempt_count == 1


def test_expired_claim_recovery_respects_batch_size(
    db_session: Session,
) -> None:
    first_payment = create_pending_payment(db_session)
    second_payment = create_pending_payment(db_session)

    first_outbox = get_outbox(db_session, first_payment.id)
    second_outbox = get_outbox(db_session, second_payment.id)
    assert first_outbox is not None
    assert second_outbox is not None

    expired_at = datetime.now(UTC) - timedelta(minutes=10)
    first_outbox.status = "processing"
    first_outbox.claimed_at = expired_at
    second_outbox.status = "processing"
    second_outbox.claimed_at = expired_at
    db_session.flush()

    count = mark_expired_worker_subscription_claims_uncertain(
        db_session,
        lease_duration=timedelta(minutes=5),
        batch_size=1,
    )

    assert count == 1
    assert sum(outbox.status == "uncertain" for outbox in (first_outbox, second_outbox)) == 1
    assert sum(outbox.status == "processing" for outbox in (first_outbox, second_outbox)) == 1


@pytest.mark.parametrize(
    "batch_size",
    [0, -1, True, False, 1.5, "1"],
)
def test_expired_claim_recovery_rejects_invalid_batch_size(
    db_session: Session,
    batch_size: object,
) -> None:
    with pytest.raises(ValueError, match="Batch size"):
        mark_expired_worker_subscription_claims_uncertain(
            db_session,
            batch_size=batch_size,
        )


@pytest.mark.parametrize(
    "lease_duration",
    [None, "5 minutes", timedelta(0), timedelta(seconds=-1)],
)
def test_expired_claim_recovery_rejects_invalid_lease_duration(
    db_session: Session,
    lease_duration: object,
) -> None:
    with pytest.raises(ValueError, match="Lease duration"):
        mark_expired_worker_subscription_claims_uncertain(
            db_session,
            lease_duration=lease_duration,
        )
