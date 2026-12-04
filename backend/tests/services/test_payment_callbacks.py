from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.database.session import engine
from app.models.employer import EmployerProfile
from app.models.identity import User
from app.models.job_advertisement import (
    EmployerPostingCreditEntry,
    Payment,
    PaymentCallbackInbox,
    PaymentEvent,
)
from app.services.employers import create_employer_profile
from app.services.job_advertisements import get_employer_posting_credit_balance
from app.services.payment_callbacks import (
    _callback_from_data,
    claim_callback_inbox_entry,
    claim_next_callback_inbox_entry,
    grant_verified_payment,
    process_claimed_callback_inbox_entry,
    process_mpesa_callback,
    receive_mpesa_callback,
    recover_expired_callback_claims,
)
from app.services.payment_dispatch import (
    build_stk_push_request,
    claim_next_payment,
    record_submission_success,
)
from app.services.payment_providers import (
    FakePaymentProvider,
    PaymentProviderError,
    StkStatus,
    parse_stk_callback,
    validate_stk_status,
)
from app.services.payments import ADDITIONAL_PURPOSE, INITIAL_PURPOSE, initiate_payment

RECEIPT = "RCPT123ABC"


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


def create_test_employer(db: Session) -> tuple[User, EmployerProfile]:
    unique_id = uuid4().hex[:12]
    user = User(
        full_name="Callback Test User",
        username=f"callback_{unique_id}",
        username_key=f"callback_{unique_id}",
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash="test-password-hash",
        account_status="active",
        phone_verified_at=datetime.now(UTC),
    )
    db.add(user)
    db.flush()
    employer = create_employer_profile(db, user.id, employer_type="individual")
    return user, employer


def start(db, user, provider, purpose=INITIAL_PURPOSE) -> Payment:
    payment, _ = initiate_payment(
        db,
        user.id,
        purpose=purpose,
        payer_phone="0712345678",
        idempotency_key=f"key-{uuid4().hex}",
        provider=provider,
    )
    db.flush()

    claim = claim_next_payment(db, provider)
    assert claim is not None
    db.flush()

    result = provider.initiate_stk_push(build_stk_push_request(claim))
    assert record_submission_success(db, claim, result)
    db.flush()

    return payment


def payload(checkout, *, code=0, amount="50", receipt=RECEIPT, phone="254712345678"):
    body = {
        "MerchantRequestID": "merchant-1",
        "CheckoutRequestID": checkout,
        "ResultCode": code,
        "ResultDesc": "result",
    }
    if code == 0:
        body["CallbackMetadata"] = {
            "Item": [
                {"Name": "Amount", "Value": float(amount)},
                {"Name": "MpesaReceiptNumber", "Value": receipt},
                {"Name": "PhoneNumber", "Value": int(phone)},
            ]
        }
    return {"Body": {"stkCallback": body}}


def confirm(provider, payment, amount="50", receipt=RECEIPT, code=0) -> None:
    provider.statuses[payment.provider_reference] = StkStatus(
        result_code=code,
        amount=Decimal(amount),
        receipt=receipt,
    )


def ledger_entries(db, employer):
    return db.query(EmployerPostingCreditEntry).filter_by(employer_profile_id=employer.id).all()


def test_verified_callback_grants_initial_package(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    confirm(provider, payment)

    outcome = process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    assert outcome == "granted"
    assert payment.status == "succeeded"
    assert payment.mpesa_receipt_number == RECEIPT
    assert payment.verified_at is not None
    assert payment.callback_received_at is not None
    assert get_employer_posting_credit_balance(db_session, employer.id) == 5
    entries = ledger_entries(db_session, employer)
    assert [(e.entry_type, e.credit_delta, e.payment_id) for e in entries] == [
        ("initial_grant", 5, payment.id)
    ]
    kinds = sorted(
        e.event_type for e in db_session.query(PaymentEvent).filter_by(payment_id=payment.id)
    )
    assert kinds == ["callback", "status_query"]


def test_verified_callback_grants_single_additional_credit(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider, ADDITIONAL_PURPOSE)
    confirm(provider, payment)

    outcome = process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    assert outcome == "granted"
    entries = ledger_entries(db_session, employer)
    assert [(e.entry_type, e.credit_delta) for e in entries] == [("additional_purchase", 1)]


def test_replayed_callback_does_not_grant_twice(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    confirm(provider, payment)
    body = payload(payment.provider_reference)

    first = process_mpesa_callback(db_session, provider, body)
    second = process_mpesa_callback(db_session, provider, body)

    assert (first, second) == ("granted", "duplicate")
    assert get_employer_posting_credit_balance(db_session, employer.id) == 5
    assert len(ledger_entries(db_session, employer)) == 1


def test_callback_with_wrong_amount_is_rejected(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    confirm(provider, payment)

    outcome = process_mpesa_callback(
        db_session, provider, payload(payment.provider_reference, amount="10")
    )

    assert outcome == "rejected_invalid_success"
    assert payment.status == "pending"
    assert get_employer_posting_credit_balance(db_session, employer.id) == 0
    assert provider.queried == []


def test_status_query_disagreement_blocks_credits(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    confirm(provider, payment, amount="10")

    outcome = process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    assert outcome == "verification_failed"
    assert payment.status == "pending"
    assert get_employer_posting_credit_balance(db_session, employer.id) == 0


def test_unavailable_status_query_leaves_payment_pending(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)

    outcome = process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    assert outcome == "verification_unavailable"
    assert payment.status == "pending"
    assert get_employer_posting_credit_balance(db_session, employer.id) == 0


@pytest.mark.parametrize(("code", "expected"), [(1, "failed"), (1032, "cancelled")])
def test_unsuccessful_callback_closes_payment_without_credits(
    db_session: Session, code: int, expected: str
) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)

    outcome = process_mpesa_callback(
        db_session, provider, payload(payment.provider_reference, code=code)
    )

    assert outcome == "payment_failed"
    assert payment.status == expected
    assert get_employer_posting_credit_balance(db_session, employer.id) == 0


def test_late_success_after_failure_is_honoured_once_verified(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    process_mpesa_callback(db_session, provider, payload(payment.provider_reference, code=1))
    assert payment.status == "failed"
    confirm(provider, payment)

    outcome = process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    assert outcome == "granted"
    assert payment.status == "succeeded"
    assert get_employer_posting_credit_balance(db_session, employer.id) == 5


def test_late_success_conflicting_with_new_initial_purchase_needs_review(
    db_session: Session,
) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    first = start(db_session, user, provider)
    process_mpesa_callback(db_session, provider, payload(first.provider_reference, code=1))
    second = start(db_session, user, provider)
    assert second.status == "pending"
    confirm(provider, first)

    outcome = process_mpesa_callback(db_session, provider, payload(first.provider_reference))

    assert outcome == "needs_review"
    db_session.refresh(first)
    assert first.status == "failed"
    assert get_employer_posting_credit_balance(db_session, employer.id) == 0


def test_unknown_checkout_is_recorded_and_ignored(db_session: Session) -> None:
    provider = FakePaymentProvider()

    outcome = process_mpesa_callback(db_session, provider, payload("fake-checkout-unknown"))

    assert outcome == "unknown_payment"
    event = db_session.query(PaymentEvent).filter_by(outcome="unknown_payment").one()
    assert event.payment_id is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"Body": {}},
        {"Body": {"stkCallback": {"CheckoutRequestID": "x", "ResultCode": "abc"}}},
    ],
)
def test_malformed_callbacks_are_rejected(db_session: Session, body: dict) -> None:
    outcome = process_mpesa_callback(db_session, FakePaymentProvider(), body)

    assert outcome == "malformed"


def test_receipt_number_cannot_grant_two_payments(db_session: Session) -> None:
    first_user, first_employer = create_test_employer(db_session)
    second_user, second_employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    first = start(db_session, first_user, provider)
    second = start(db_session, second_user, provider)
    confirm(provider, first)
    confirm(provider, second)
    process_mpesa_callback(db_session, provider, payload(first.provider_reference))

    outcome = process_mpesa_callback(db_session, provider, payload(second.provider_reference))

    assert outcome == "duplicate_receipt"
    assert second.status == "pending"
    assert get_employer_posting_credit_balance(db_session, second_employer.id) == 0
    assert get_employer_posting_credit_balance(db_session, first_employer.id) == 5


def test_database_rejects_duplicate_receipt_during_credit_grant(
    db_session: Session,
) -> None:
    first_user, first_employer = create_test_employer(db_session)
    second_user, second_employer = create_test_employer(db_session)
    provider = FakePaymentProvider()

    first = start(db_session, first_user, provider)
    second = start(db_session, second_user, provider)

    confirm(provider, first)
    assert (
        process_mpesa_callback(
            db_session,
            provider,
            payload(first.provider_reference),
        )
        == "granted"
    )

    granted = grant_verified_payment(
        db_session,
        second,
        RECEIPT,
        datetime.now(UTC),
    )

    assert granted is False

    db_session.refresh(first)
    db_session.refresh(second)

    assert first.status == "succeeded"
    assert first.mpesa_receipt_number == RECEIPT
    assert second.status == "pending"
    assert second.mpesa_receipt_number is None
    assert get_employer_posting_credit_balance(db_session, first_employer.id) == 5
    assert get_employer_posting_credit_balance(db_session, second_employer.id) == 0
    assert ledger_entries(db_session, second_employer) == []


def test_stored_events_do_not_contain_the_payer_phone(db_session: Session) -> None:
    user, _ = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    confirm(provider, payment)

    process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    stored = [
        str(e.payload) for e in db_session.query(PaymentEvent).filter_by(payment_id=payment.id)
    ]
    assert stored
    assert all("254712345678" not in text for text in stored)


def test_claimed_inbox_callback_is_processed_and_grants_credits(
    db_session: Session,
) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    confirm(provider, payment)

    inbox_id, outcome = receive_mpesa_callback(
        db_session,
        provider,
        payload(payment.provider_reference),
    )
    assert outcome == "accepted"
    assert inbox_id is not None

    inbox_entry = db_session.get(PaymentCallbackInbox, inbox_id)
    assert inbox_entry is not None
    assert inbox_entry.callback_data == {
        "result_code": 0,
        "amount": "50.0",
        "receipt": RECEIPT,
    }

    claimed_at = claim_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None
    db_session.flush()

    outcome = process_claimed_callback_inbox_entry(
        db_session,
        provider,
        inbox_id,
        claimed_at,
    )

    db_session.refresh(inbox_entry)
    assert outcome == "granted"
    assert inbox_entry.status == "processed"
    assert inbox_entry.claimed_at is None
    assert inbox_entry.processed_at is not None
    assert get_employer_posting_credit_balance(db_session, employer.id) == 5


def test_expired_callback_claim_is_recovered_and_old_worker_is_rejected(
    db_session: Session,
) -> None:
    user, _ = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)

    inbox_id, outcome = receive_mpesa_callback(
        db_session,
        provider,
        payload(payment.provider_reference),
    )
    assert outcome == "accepted"
    assert inbox_id is not None

    claimed_at = claim_callback_inbox_entry(db_session, provider, inbox_id)
    assert claimed_at is not None

    inbox_entry = db_session.get(PaymentCallbackInbox, inbox_id)
    assert inbox_entry is not None
    inbox_entry.claimed_at = datetime.now(UTC) - timedelta(minutes=10)
    db_session.flush()

    recovered = recover_expired_callback_claims(
        db_session,
        lease_duration=timedelta(minutes=5),
        batch_size=10,
    )
    db_session.refresh(inbox_entry)

    assert recovered == 1
    assert inbox_entry.status == "received"
    assert inbox_entry.claimed_at is None

    outcome = process_claimed_callback_inbox_entry(
        db_session,
        provider,
        inbox_id,
        claimed_at,
    )
    assert outcome == "stale_claim"
    assert inbox_entry.status == "received"


def test_callback_worker_claims_only_due_entries(
    db_session: Session,
) -> None:
    user, _ = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)

    inbox_id, outcome = receive_mpesa_callback(
        db_session,
        provider,
        payload(payment.provider_reference),
    )
    assert outcome == "accepted"
    assert inbox_id is not None

    inbox_entry = db_session.get(PaymentCallbackInbox, inbox_id)
    assert inbox_entry is not None
    inbox_entry.available_at = datetime.now(UTC) + timedelta(minutes=5)
    db_session.flush()

    claim = claim_next_callback_inbox_entry(db_session, provider)

    assert claim is None
    assert inbox_entry.status == "received"


@pytest.mark.parametrize("result_code", [True, False, 1.5, "0", None])
def test_stk_callback_parser_rejects_invalid_result_codes(result_code) -> None:
    body = payload("checkout-1")
    body["Body"]["stkCallback"]["ResultCode"] = result_code

    with pytest.raises(PaymentProviderError):
        parse_stk_callback(body)


@pytest.mark.parametrize(
    "amount",
    [True, False, "50", "invalid", 0, -1, float("nan"), float("inf")],
)
def test_stk_callback_parser_rejects_invalid_amounts(amount) -> None:
    body = payload("checkout-1")
    body["Body"]["stkCallback"]["CallbackMetadata"]["Item"][0]["Value"] = amount

    with pytest.raises(PaymentProviderError):
        parse_stk_callback(body)


@pytest.mark.parametrize("receipt", ["", "   ", 123, "R" * 41])
def test_stk_callback_parser_rejects_invalid_receipts(receipt) -> None:
    body = payload("checkout-1")
    body["Body"]["stkCallback"]["CallbackMetadata"]["Item"][1]["Value"] = receipt

    with pytest.raises(PaymentProviderError):
        parse_stk_callback(body)


@pytest.mark.parametrize(
    "metadata",
    [None, [], {"Item": {}}, {"Item": [None]}],
)
def test_stk_callback_parser_rejects_malformed_metadata(metadata) -> None:
    body = payload("checkout-1")
    body["Body"]["stkCallback"]["CallbackMetadata"] = metadata

    with pytest.raises(PaymentProviderError):
        parse_stk_callback(body)


def test_stk_callback_parser_accepts_valid_numeric_amount() -> None:
    body = payload("checkout-1", amount="50.00")

    callback = parse_stk_callback(body)

    assert callback.result_code == 0
    assert callback.amount == Decimal("50.0")
    assert callback.receipt == RECEIPT


def test_stk_callback_parser_accepts_failure_without_metadata() -> None:
    body = payload("checkout-1", code=1032)

    callback = parse_stk_callback(body)

    assert callback.result_code == 1032
    assert callback.amount is None
    assert callback.receipt is None


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity", "-Infinity"])
def test_stored_callback_rejects_invalid_amounts(amount) -> None:
    with pytest.raises(ValueError):
        _callback_from_data(
            "checkout-1",
            {"result_code": 0, "amount": amount, "receipt": RECEIPT},
        )


@pytest.mark.parametrize("receipt", ["", "   ", "R" * 41, 123])
def test_stored_callback_rejects_invalid_receipts(receipt) -> None:
    with pytest.raises(ValueError):
        _callback_from_data(
            "checkout-1",
            {"result_code": 0, "amount": "50", "receipt": receipt},
        )


@pytest.mark.parametrize("reference", ["", "   ", "C" * 161, None])
def test_stored_callback_rejects_invalid_references(reference) -> None:
    with pytest.raises(ValueError):
        _callback_from_data(
            reference,
            {"result_code": 0, "amount": "50", "receipt": RECEIPT},
        )


def test_stored_callback_accepts_valid_data() -> None:
    callback = _callback_from_data(
        "checkout-1",
        {"result_code": 0, "amount": "50.00", "receipt": RECEIPT},
    )

    assert callback.checkout_request_id == "checkout-1"
    assert callback.result_code == 0
    assert callback.amount == Decimal("50.00")
    assert callback.receipt == RECEIPT


@pytest.mark.parametrize("result_code", [True, False, 1.5, "0", -1])
def test_stk_status_validator_rejects_invalid_result_codes(result_code) -> None:
    status = StkStatus(result_code=result_code)

    with pytest.raises(PaymentProviderError):
        validate_stk_status(status)


@pytest.mark.parametrize(
    "amount",
    [
        True,
        "50",
        Decimal("0"),
        Decimal("-1"),
        Decimal("NaN"),
        Decimal("Infinity"),
    ],
)
def test_stk_status_validator_rejects_invalid_amounts(amount) -> None:
    status = StkStatus(result_code=0, amount=amount)

    with pytest.raises(PaymentProviderError):
        validate_stk_status(status)


@pytest.mark.parametrize("receipt", ["", "   ", 123, "R" * 41])
def test_stk_status_validator_rejects_invalid_receipts(receipt) -> None:
    status = StkStatus(result_code=0, receipt=receipt)

    with pytest.raises(PaymentProviderError):
        validate_stk_status(status)


def test_stk_status_validator_accepts_valid_success() -> None:
    status = StkStatus(0, Decimal("50.00"), RECEIPT)

    assert validate_stk_status(status) is status


def test_stk_status_validator_accepts_failure_without_details() -> None:
    status = StkStatus(1032)

    assert validate_stk_status(status) is status


def test_stk_status_validator_rejects_wrong_response_type() -> None:
    with pytest.raises(PaymentProviderError):
        validate_stk_status({"result_code": 0, "amount": "50"})


def test_malformed_provider_status_requires_review(db_session: Session) -> None:
    user, employer = create_test_employer(db_session)
    provider = FakePaymentProvider()
    payment = start(db_session, user, provider)
    provider.statuses[payment.provider_reference] = StkStatus(result_code=True)

    outcome = process_mpesa_callback(db_session, provider, payload(payment.provider_reference))

    assert outcome == "needs_review"
    assert payment.status == "pending"
    assert get_employer_posting_credit_balance(db_session, employer.id) == 0
    events = db_session.query(PaymentEvent).filter_by(payment_id=payment.id).all()
    assert any(
        event.event_type == "status_query" and event.outcome == "invalid_provider_response"
        for event in events
    )
