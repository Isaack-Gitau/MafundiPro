from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)
from app.schemas.auth import RegistrationCreate
from app.services.registration import register_user
from app.services.verification_delivery import (
    claim_next_verification_delivery,
    mark_expired_verification_delivery_claims_uncertain,
    record_verification_delivery_rejection,
    record_verification_delivery_success,
    record_verification_delivery_uncertain,
)


@pytest.fixture
def test_engine():
    engine = create_engine(
        settings.database_url.set(database="mafundipro_test"),
        pool_pre_ping=True,
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db_session(test_engine) -> Generator[Session]:
    with test_engine.connect() as connection:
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


@pytest.fixture(autouse=True)
def configure_delivery_encryption_key(monkeypatch):
    monkeypatch.setattr(
        settings,
        "verification_delivery_encryption_key",
        SecretStr(Fernet.generate_key().decode("ascii")),
    )


def create_registration(
    db: Session,
    *,
    channel: str = "whatsapp",
    with_email: bool = False,
) -> tuple[User, VerificationChallenge, VerificationDeliveryOutbox]:
    unique = uuid4().hex[:12]
    values = {
        "full_name": "Verification Dispatch Test",
        "username": f"verify_{unique}",
        "phone_number": f"07{uuid4().int % 100_000_000:08d}",
        "password": "a-secure-password-123",
    }
    if with_email:
        values["email"] = f"{unique}@example.com"
        values["verification_channel"] = channel

    user = register_user(db, RegistrationCreate(**values))
    challenge = db.scalar(
        select(VerificationChallenge).where(VerificationChallenge.user_id == user.id)
    )
    assert challenge is not None

    outbox = db.scalar(
        select(VerificationDeliveryOutbox).where(
            VerificationDeliveryOutbox.challenge_id == challenge.id
        )
    )
    assert outbox is not None
    return user, challenge, outbox


def test_claim_returns_encrypted_snapshot_and_marks_processing(
    db_session: Session,
) -> None:
    user, challenge, outbox = create_registration(db_session)

    claim = claim_next_verification_delivery(db_session)

    assert claim is not None
    assert claim.outbox_id == outbox.id
    assert claim.challenge_id == challenge.id
    assert claim.user_id == user.id
    assert claim.channel == "whatsapp"
    assert claim.destination == user.phone_number
    assert claim.encrypted_payload == outbox.encrypted_payload
    assert outbox.status == "processing"
    assert outbox.attempt_count == 1
    assert outbox.claimed_at == claim.claimed_at
    assert outbox.encrypted_payload is not None


def test_claim_supports_email_registration_delivery(
    db_session: Session,
) -> None:
    user, challenge, outbox = create_registration(
        db_session,
        channel="email",
        with_email=True,
    )

    claim = claim_next_verification_delivery(db_session)

    assert claim is not None
    assert claim.channel == "email"
    assert claim.destination == user.email
    assert claim.challenge_id == challenge.id
    assert outbox.status == "processing"


@pytest.mark.parametrize(
    "invalid_state",
    [
        "outbox_expired",
        "challenge_expired",
        "challenge_consumed",
        "challenge_invalidated",
        "user_active",
        "user_suspended",
        "wrong_purpose",
        "legacy_channel",
        "channel_mismatch",
        "destination_mismatch",
    ],
)
def test_claim_cancels_invalid_registration_delivery(
    db_session: Session,
    invalid_state: str,
) -> None:
    user, challenge, outbox = create_registration(db_session)
    past = datetime.now(UTC) - timedelta(minutes=1)

    if invalid_state == "outbox_expired":
        outbox.expires_at = past
    elif invalid_state == "challenge_expired":
        challenge.expires_at = past
    elif invalid_state == "challenge_consumed":
        challenge.consumed_at = datetime.now(UTC)
    elif invalid_state == "challenge_invalidated":
        challenge.invalidated_at = datetime.now(UTC)
    elif invalid_state == "user_active":
        user.account_status = "active"
    elif invalid_state == "user_suspended":
        user.account_status = "suspended"
    elif invalid_state == "wrong_purpose":
        challenge.purpose = "phone_change"
    elif invalid_state == "legacy_channel":
        challenge.channel = "legacy"
    elif invalid_state == "channel_mismatch":
        user.registration_verification_channel = "email"
    elif invalid_state == "destination_mismatch":
        challenge.destination = "+254700000000"

    db_session.flush()

    claim = claim_next_verification_delivery(db_session)

    assert claim is None
    assert outbox.status == "cancelled"
    assert outbox.encrypted_payload is None
    assert outbox.claimed_at is None
    assert outbox.submitted_at is None
    assert outbox.last_error is not None


def test_success_marks_submitted_and_erases_encrypted_payload(
    db_session: Session,
) -> None:
    _, _, outbox = create_registration(db_session)
    claim = claim_next_verification_delivery(db_session)
    assert claim is not None

    submitted_at = datetime.now(UTC)
    recorded = record_verification_delivery_success(
        db_session,
        claim,
        submitted_at=submitted_at,
    )

    assert recorded is True
    assert outbox.status == "submitted"
    assert outbox.submitted_at == submitted_at
    assert outbox.encrypted_payload is None
    assert outbox.claimed_at is None
    assert outbox.last_error is None


def test_definite_rejection_marks_failed_and_erases_payload(
    db_session: Session,
) -> None:
    _, _, outbox = create_registration(db_session)
    claim = claim_next_verification_delivery(db_session)
    assert claim is not None

    recorded = record_verification_delivery_rejection(db_session, claim)

    assert recorded is True
    assert outbox.status == "failed"
    assert outbox.last_error == "provider_rejected"
    assert outbox.encrypted_payload is None
    assert outbox.claimed_at is None
    assert outbox.submitted_at is None


def test_uncertain_outcome_does_not_persist_exception_message(
    db_session: Session,
) -> None:
    _, _, outbox = create_registration(db_session)
    claim = claim_next_verification_delivery(db_session)
    assert claim is not None

    secret_message = "provider response contained sensitive destination data"
    error = RuntimeError(secret_message)

    recorded = record_verification_delivery_uncertain(
        db_session,
        claim,
        error,
    )

    assert recorded is True
    assert outbox.status == "uncertain"
    assert outbox.last_error == "provider_outcome_uncertain:RuntimeError"
    assert secret_message not in outbox.last_error
    assert outbox.encrypted_payload is None
    assert outbox.claimed_at is None
    assert outbox.submitted_at is None


def test_stale_claim_cannot_change_outbox_state(
    db_session: Session,
) -> None:
    _, _, outbox = create_registration(db_session)
    claim = claim_next_verification_delivery(db_session)
    assert claim is not None

    outbox.claimed_at = claim.claimed_at + timedelta(seconds=1)
    db_session.flush()

    recorded = record_verification_delivery_success(db_session, claim)

    assert recorded is False
    assert outbox.status == "processing"
    assert outbox.encrypted_payload is not None
    assert outbox.submitted_at is None


def test_expired_claim_is_quarantined_without_resubmission(
    db_session: Session,
) -> None:
    _, _, outbox = create_registration(db_session)
    claim = claim_next_verification_delivery(db_session)
    assert claim is not None

    outbox.claimed_at = datetime.now(UTC) - timedelta(minutes=10)
    db_session.flush()

    recovered = mark_expired_verification_delivery_claims_uncertain(
        db_session,
        lease_duration=timedelta(minutes=5),
        batch_size=10,
    )

    assert recovered == 1
    assert outbox.status == "uncertain"
    assert outbox.last_error == "claim_lease_expired"
    assert outbox.encrypted_payload is None
    assert outbox.claimed_at is None

    assert claim_next_verification_delivery(db_session) is None


@pytest.mark.parametrize(
    ("lease_duration", "batch_size"),
    [
        (timedelta(0), 10),
        (timedelta(seconds=-1), 10),
        (timedelta(minutes=5), 0),
        (timedelta(minutes=5), 501),
        (timedelta(minutes=5), True),
    ],
)
def test_expired_claim_recovery_rejects_invalid_limits(
    db_session: Session,
    lease_duration: timedelta,
    batch_size: int,
) -> None:
    with pytest.raises(ValueError):
        mark_expired_verification_delivery_claims_uncertain(
            db_session,
            lease_duration=lease_duration,
            batch_size=batch_size,
        )


def test_claim_does_not_commit_callers_transaction(
    db_session: Session,
) -> None:
    _, _, outbox = create_registration(db_session)

    claim = claim_next_verification_delivery(db_session)

    assert claim is not None
    assert db_session.in_transaction()
    assert outbox.status == "processing"
