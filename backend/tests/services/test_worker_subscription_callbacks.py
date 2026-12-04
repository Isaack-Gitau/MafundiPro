from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.session import engine
from app.models.identity import User
from app.models.payment_receipt import PaymentReceipt
from app.models.worker_subscription import (
    WorkerSubscription,
    WorkerSubscriptionCallbackInbox,
    WorkerSubscriptionPayment,
    WorkerSubscriptionPeriod,
)
from app.services.payment_providers import FakePaymentProvider, StkStatus
from app.services.worker_subscription_callbacks import (
    claim_next_worker_subscription_callback,
    claim_worker_subscription_callback_inbox_entry,
    grant_verified_worker_subscription,
    process_claimed_worker_subscription_callback,
    receive_worker_subscription_callback,
    recover_expired_worker_subscription_callback_claims,
)
from app.services.worker_subscription_payments import (
    initiate_worker_subscription_payment,
)

RECEIPT = "WORKER123ABC"
CHECKOUT = "worker-callback-checkout"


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


def create_payment(
    db: Session,
    provider: FakePaymentProvider,
    *,
    checkout: str | None = CHECKOUT,
) -> WorkerSubscriptionPayment:
    unique_id = uuid4().hex[:12]
    user = User(
        full_name="Worker Callback Test User",
        username=f"worker_callback_{unique_id}",
        username_key=f"worker_callback_{unique_id}",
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
        idempotency_key=f"worker-callback-{uuid4().hex}",
        provider=provider,
    )
    assert created is True

    payment.provider_reference = checkout
    db.flush()
    return payment


def callback_payload(
    checkout: str,
    *,
    amount: str = "50.00",
    receipt: str = RECEIPT,
) -> dict:
    return {
        "Body": {
            "stkCallback": {
                "MerchantRequestID": "worker-merchant-test",
                "CheckoutRequestID": checkout,
                "ResultCode": 0,
                "ResultDesc": "The service request is processed successfully.",
                "CallbackMetadata": {
                    "Item": [
                        {"Name": "Amount", "Value": float(amount)},
                        {"Name": "MpesaReceiptNumber", "Value": receipt},
                        {"Name": "PhoneNumber", "Value": 254712345678},
                    ]
                },
            }
        }
    }


def test_receiver_accepts_first_delivery_and_deduplicates_retries(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)

    first_id, first_outcome = receive_worker_subscription_callback(
        db_session,
        provider,
        callback_payload(payment.provider_reference),
    )
    duplicate_id, duplicate_outcome = receive_worker_subscription_callback(
        db_session,
        provider,
        callback_payload(
            payment.provider_reference,
            amount="75.00",
            receipt="DIFFERENT123",
        ),
    )

    assert first_id is not None
    assert first_outcome == "accepted"
    assert duplicate_id == first_id
    assert duplicate_outcome == "duplicate"

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, first_id)
    assert inbox is not None
    assert inbox.payment_id == payment.id
    assert inbox.callback_data == {
        "result_code": 0,
        "amount": "50.0",
        "receipt": RECEIPT,
    }

    count = db_session.scalar(
        select(func.count())
        .select_from(WorkerSubscriptionCallbackInbox)
        .where(
            WorkerSubscriptionCallbackInbox.provider == provider.name,
            WorkerSubscriptionCallbackInbox.provider_environment == provider.environment,
            WorkerSubscriptionCallbackInbox.provider_reference == payment.provider_reference,
        )
    )
    assert count == 1


def test_duplicate_early_callback_attaches_payment_and_wakes_inbox(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider, checkout=None)
    checkout = "worker-callback-arrived-before-submission"

    inbox_id, outcome = receive_worker_subscription_callback(
        db_session,
        provider,
        callback_payload(checkout),
    )

    assert inbox_id is not None
    assert outcome == "accepted"

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert inbox is not None
    assert inbox.payment_id is None
    assert inbox.status == "unmatched"

    payment.provider_reference = checkout
    db_session.flush()

    duplicate_id, duplicate_outcome = receive_worker_subscription_callback(
        db_session,
        provider,
        callback_payload(checkout),
    )

    assert duplicate_id == inbox_id
    assert duplicate_outcome == "duplicate"
    assert inbox.payment_id == payment.id
    assert inbox.status == "received"
    assert inbox.claimed_at is None
    assert inbox.last_error is None


def test_claimed_successful_callback_grants_one_subscription_period(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    provider.statuses[payment.provider_reference] = StkStatus(
        result_code=0,
        amount=Decimal("50.00"),
        receipt=RECEIPT,
    )

    inbox_id, outcome = receive_worker_subscription_callback(
        db_session,
        provider,
        callback_payload(payment.provider_reference),
    )
    assert inbox_id is not None
    assert outcome == "accepted"

    claimed_at = claim_worker_subscription_callback_inbox_entry(
        db_session,
        provider,
        inbox_id,
    )
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session,
        provider,
        inbox_id,
        claimed_at,
    )

    assert result == "granted"
    assert payment.status == "succeeded"
    assert payment.verified_at is not None

    period = db_session.scalar(
        select(WorkerSubscriptionPeriod).where(WorkerSubscriptionPeriod.payment_id == payment.id)
    )
    assert period is not None
    assert period.user_id == payment.user_id
    assert period.grace_period_days == payment.grace_period_days
    assert period.ends_at > period.starts_at

    receipt = db_session.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.provider == payment.provider,
            PaymentReceipt.provider_environment == payment.provider_environment,
            PaymentReceipt.receipt_number == RECEIPT,
        )
    )
    assert receipt is not None
    assert receipt.workflow == "worker"
    assert receipt.payment_id == payment.id

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert inbox is not None
    assert inbox.status == "processed"
    assert inbox.processed_at is not None
    assert inbox.claimed_at is None

    period_count = db_session.scalar(
        select(func.count())
        .select_from(WorkerSubscriptionPeriod)
        .where(WorkerSubscriptionPeriod.payment_id == payment.id)
    )
    assert period_count == 1


def test_failed_callback_marks_payment_failed_without_provider_query(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    payload = {
        "Body": {
            "stkCallback": {
                "MerchantRequestID": "worker-merchant-test",
                "CheckoutRequestID": payment.provider_reference,
                "ResultCode": 1032,
                "ResultDesc": "Request cancelled by user.",
            }
        }
    }

    inbox_id, outcome = receive_worker_subscription_callback(db_session, provider, payload)
    assert inbox_id is not None
    assert outcome == "accepted"
    claimed_at = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, claimed_at
    )

    assert result == "payment_failed"
    assert payment.status == "cancelled"
    assert provider.queried == []
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 0


def test_provider_unavailable_callback_is_returned_to_retry_queue(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    inbox_id, outcome = receive_worker_subscription_callback(
        db_session, provider, callback_payload(payment.provider_reference)
    )
    assert inbox_id is not None
    assert outcome == "accepted"
    claimed_at = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, claimed_at
    )

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert result == "verification_unavailable"
    assert payment.status == "pending"
    assert inbox is not None
    assert inbox.status == "received"
    assert inbox.claimed_at is None
    assert inbox.available_at > claimed_at
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 0


def test_provider_status_mismatch_does_not_grant_subscription(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    provider.statuses[payment.provider_reference] = StkStatus(
        result_code=0,
        amount=Decimal("50.00"),
        receipt="A_DIFFERENT_RECEIPT",
    )
    inbox_id, outcome = receive_worker_subscription_callback(
        db_session, provider, callback_payload(payment.provider_reference)
    )
    assert inbox_id is not None
    assert outcome == "accepted"
    claimed_at = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, claimed_at
    )

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert result == "verification_failed"
    assert payment.status == "pending"
    assert inbox is not None
    assert inbox.status == "processed"
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 0
    assert db_session.scalar(select(func.count()).select_from(PaymentReceipt)) == 0


def test_invalid_provider_status_requires_review_without_grant(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    provider.statuses[payment.provider_reference] = object()
    inbox_id, outcome = receive_worker_subscription_callback(
        db_session, provider, callback_payload(payment.provider_reference)
    )
    assert inbox_id is not None
    assert outcome == "accepted"
    claimed_at = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, claimed_at
    )

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert result == "needs_review"
    assert payment.status == "pending"
    assert inbox is not None
    assert inbox.status == "processed"
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 0


def test_receipt_conflict_does_not_create_empty_worker_subscription(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)

    db_session.add(
        PaymentReceipt(
            workflow="employer",
            payment_id=uuid4(),
            provider=payment.provider,
            provider_environment=payment.provider_environment,
            receipt_number=RECEIPT,
        )
    )
    db_session.flush()

    granted = grant_verified_worker_subscription(
        db_session,
        payment,
        RECEIPT,
        datetime.now(UTC),
    )

    assert granted is False
    assert payment.status == "pending"

    subscription_count = db_session.scalar(
        select(func.count())
        .select_from(WorkerSubscription)
        .where(WorkerSubscription.user_id == payment.user_id)
    )
    period_count = db_session.scalar(
        select(func.count())
        .select_from(WorkerSubscriptionPeriod)
        .where(WorkerSubscriptionPeriod.payment_id == payment.id)
    )

    assert subscription_count == 0
    assert period_count == 0

    receipt = db_session.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.provider == payment.provider,
            PaymentReceipt.provider_environment == payment.provider_environment,
            PaymentReceipt.receipt_number == RECEIPT,
        )
    )
    assert receipt is not None
    assert receipt.workflow == "employer"


def test_employer_receipt_cannot_be_reused_for_worker_subscription(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)

    db_session.add(
        PaymentReceipt(
            workflow="employer",
            payment_id=uuid4(),
            provider=payment.provider,
            provider_environment=payment.provider_environment,
            receipt_number=RECEIPT,
        )
    )
    db_session.flush()

    provider.statuses[payment.provider_reference] = StkStatus(
        result_code=0,
        amount=payment.amount,
        receipt=RECEIPT,
    )

    inbox_id, outcome = receive_worker_subscription_callback(
        db_session, provider, callback_payload(payment.provider_reference)
    )
    assert inbox_id is not None
    assert outcome == "accepted"

    claimed_at = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, claimed_at
    )

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    receipt = db_session.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.provider == payment.provider,
            PaymentReceipt.provider_environment == payment.provider_environment,
            PaymentReceipt.receipt_number == RECEIPT,
        )
    )

    assert result == "duplicate_receipt"
    assert payment.status == "pending"
    assert receipt is not None
    assert receipt.workflow == "employer"
    assert inbox is not None
    assert inbox.status == "processed"
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 0


def test_callback_amount_mismatch_is_rejected_before_provider_query(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)

    inbox_id, outcome = receive_worker_subscription_callback(
        db_session,
        provider,
        callback_payload(payment.provider_reference, amount="75.00"),
    )
    assert inbox_id is not None
    assert outcome == "accepted"

    claimed_at = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, claimed_at
    )

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert result == "rejected_invalid_success"
    assert payment.status == "pending"
    assert provider.queried == []
    assert inbox is not None
    assert inbox.status == "processed"
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 0
    assert db_session.scalar(select(func.count()).select_from(PaymentReceipt)) == 0


def test_expired_callback_claim_is_recovered_and_old_worker_is_rejected(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    inbox_id, outcome = receive_worker_subscription_callback(
        db_session, provider, callback_payload(payment.provider_reference)
    )
    assert inbox_id is not None
    assert outcome == "accepted"

    original_claim = claim_worker_subscription_callback_inbox_entry(db_session, provider, inbox_id)
    assert original_claim is not None

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert inbox is not None
    inbox.claimed_at = datetime.now(UTC) - timedelta(minutes=10)
    db_session.flush()

    recovered = recover_expired_worker_subscription_callback_claims(
        db_session,
        lease_duration=timedelta(minutes=5),
        batch_size=10,
    )
    db_session.refresh(inbox)

    assert recovered == 1
    assert inbox.status == "received"
    assert inbox.claimed_at is None
    assert inbox.available_at <= datetime.now(UTC)

    replacement_claim = claim_worker_subscription_callback_inbox_entry(
        db_session, provider, inbox_id
    )
    assert replacement_claim is not None
    assert replacement_claim != original_claim

    stale_result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, original_claim
    )
    assert stale_result == "stale_claim"
    assert inbox.status == "processing"
    assert inbox.claimed_at == replacement_claim

    provider.statuses[payment.provider_reference] = StkStatus(
        result_code=0,
        amount=payment.amount,
        receipt=RECEIPT,
    )
    result = process_claimed_worker_subscription_callback(
        db_session, provider, inbox_id, replacement_claim
    )

    assert result == "granted"
    db_session.refresh(inbox)
    assert inbox.status == "processed"
    assert inbox.claimed_at is None
    assert db_session.scalar(select(func.count()).select_from(WorkerSubscriptionPeriod)) == 1


def test_worker_callback_dispatcher_skips_future_due_time(
    db_session: Session,
) -> None:
    provider = FakePaymentProvider()
    payment = create_payment(db_session, provider)
    inbox_id, outcome = receive_worker_subscription_callback(
        db_session, provider, callback_payload(payment.provider_reference)
    )
    assert inbox_id is not None
    assert outcome == "accepted"

    inbox = db_session.get(WorkerSubscriptionCallbackInbox, inbox_id)
    assert inbox is not None
    inbox.available_at = datetime.now(UTC) + timedelta(minutes=5)
    db_session.flush()

    claim = claim_next_worker_subscription_callback(db_session, provider)

    assert claim is None
    assert inbox.status == "received"
    assert inbox.claimed_at is None


def test_worker_callback_recovery_rejects_invalid_batch_size(
    db_session: Session,
) -> None:
    with pytest.raises(ValueError, match="batch_size"):
        recover_expired_worker_subscription_callback_claims(
            db_session,
            batch_size=0,
        )

    with pytest.raises(ValueError, match="batch_size"):
        recover_expired_worker_subscription_callback_claims(
            db_session,
            batch_size=True,
        )


def test_worker_callback_recovery_rejects_nonpositive_lease(
    db_session: Session,
) -> None:
    with pytest.raises(ValueError, match="lease_duration"):
        recover_expired_worker_subscription_callback_claims(
            db_session,
            lease_duration=timedelta(0),
        )
