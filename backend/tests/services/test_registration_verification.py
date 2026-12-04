import json
from collections.abc import Generator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.verification_security import decrypt_verification_payload
from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)
from app.schemas.auth import RegistrationCreate
from app.services.registration import register_user
from app.services.registration_verification import (
    MAX_VERIFICATION_ATTEMPTS,
    verify_registration_challenge,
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


@pytest.fixture
def encryption_key(monkeypatch) -> str:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(
        settings,
        "verification_delivery_encryption_key",
        SecretStr(key),
    )
    return key


def create_registration(
    db: Session,
    encryption_key: str,
    *,
    channel: str = "whatsapp",
) -> tuple[User, VerificationChallenge, VerificationDeliveryOutbox, str]:
    marker = uuid4().hex[:12]
    values = {
        "full_name": "Registration Verification Test",
        "username": f"regverify_{marker}",
        "phone_number": f"07{uuid4().int % 100_000_000:08d}",
        "password": "a-secure-password-123",
    }

    if channel == "email":
        values["email"] = f"{marker}@example.com"
        values["verification_channel"] = "email"

    user = register_user(db, RegistrationCreate(**values))
    challenge = user.verification_challenges[0]

    outbox = db.query(VerificationDeliveryOutbox).filter_by(challenge_id=challenge.id).one()

    payload = json.loads(
        decrypt_verification_payload(
            encryption_key=encryption_key,
            encrypted_payload=outbox.encrypted_payload,
        )
    )

    return user, challenge, outbox, payload["code"]


def mark_delivery_submitted(
    outbox: VerificationDeliveryOutbox,
    *,
    now: datetime,
) -> None:
    outbox.status = "submitted"
    outbox.encrypted_payload = None
    outbox.claimed_at = None
    outbox.submitted_at = now


@pytest.mark.parametrize("channel", ["whatsapp", "email"])
def test_successful_verification_activates_account_and_verifies_only_selected_channel(
    db_session: Session,
    encryption_key: str,
    channel: str,
) -> None:
    user, challenge, outbox, code = create_registration(
        db_session,
        encryption_key,
        channel=channel,
    )
    now = datetime.now(UTC)
    mark_delivery_submitted(outbox, now=now)

    verified_user = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=code,
        now=now,
    )

    assert verified_user is user
    assert user.account_status == "active"
    assert challenge.consumed_at == now
    assert challenge.invalidated_at is None

    if channel == "whatsapp":
        assert user.phone_verified_at == now
        assert user.email_verified_at is None
    else:
        assert user.email_verified_at == now
        assert user.phone_verified_at is None

    assert outbox.status == "submitted"
    assert outbox.encrypted_payload is None


def test_incorrect_code_increments_attempts_without_activating_account(
    db_session: Session,
    encryption_key: str,
) -> None:
    user, challenge, outbox, correct_code = create_registration(
        db_session,
        encryption_key,
    )
    now = datetime.now(UTC)
    mark_delivery_submitted(outbox, now=now)

    wrong_code = "000000" if correct_code != "000000" else "000001"

    result = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=wrong_code,
        now=now,
    )

    assert result is None
    assert challenge.attempts == 1
    assert challenge.invalidated_at is None
    assert challenge.consumed_at is None
    assert user.account_status == "pending_verification"
    assert user.phone_verified_at is None
    assert user.email_verified_at is None


def test_fifth_incorrect_attempt_invalidates_challenge_and_cancels_processing_delivery(
    db_session: Session,
    encryption_key: str,
) -> None:
    user, challenge, outbox, correct_code = create_registration(
        db_session,
        encryption_key,
    )
    now = datetime.now(UTC)

    outbox.status = "processing"
    outbox.claimed_at = now
    challenge.attempts = MAX_VERIFICATION_ATTEMPTS - 1

    wrong_code = "000000" if correct_code != "000000" else "000001"

    result = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=wrong_code,
        now=now,
    )

    assert result is None
    assert challenge.attempts == MAX_VERIFICATION_ATTEMPTS
    assert challenge.invalidated_at == now
    assert challenge.consumed_at is None

    assert outbox.status == "cancelled"
    assert outbox.encrypted_payload is None
    assert outbox.claimed_at is None
    assert outbox.submitted_at is None
    assert outbox.last_error == "challenge_attempt_limit"

    assert user.account_status == "pending_verification"
    assert user.phone_verified_at is None


def test_queued_delivery_cannot_be_used_to_verify_registration(
    db_session: Session,
    encryption_key: str,
) -> None:
    user, challenge, outbox, code = create_registration(
        db_session,
        encryption_key,
    )

    assert outbox.status == "queued"

    result = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=code,
    )

    assert result is None
    assert challenge.attempts == 0
    assert challenge.consumed_at is None
    assert user.account_status == "pending_verification"
    assert outbox.status == "queued"
    assert outbox.encrypted_payload is not None


def test_expired_challenge_cannot_activate_account(
    db_session: Session,
    encryption_key: str,
) -> None:
    user, challenge, outbox, code = create_registration(
        db_session,
        encryption_key,
    )
    now = datetime.now(UTC)
    mark_delivery_submitted(outbox, now=now)
    challenge.expires_at = now

    result = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=code,
        now=now,
    )

    assert result is None
    assert challenge.attempts == 0
    assert challenge.consumed_at is None
    assert user.account_status == "pending_verification"


def test_consumed_challenge_cannot_be_replayed(
    db_session: Session,
    encryption_key: str,
) -> None:
    user, challenge, outbox, code = create_registration(
        db_session,
        encryption_key,
    )
    now = datetime.now(UTC)
    mark_delivery_submitted(outbox, now=now)

    first_result = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=code,
        now=now,
    )
    assert first_result is user

    second_result = verify_registration_challenge(
        db_session,
        challenge_id=challenge.id,
        code=code,
        now=now,
    )

    assert second_result is None
    assert user.account_status == "active"
    assert challenge.consumed_at == now
