import json
from collections.abc import Generator

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import verify_password
from app.core.verification_security import (
    decrypt_verification_payload,
    verify_verification_code,
)
from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)
from app.schemas.auth import RegistrationCreate
from app.services.registration import (
    RegistrationConfigurationError,
    RegistrationConflictError,
    register_user,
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


def make_registration(**overrides) -> RegistrationCreate:
    values = {
        "full_name": "Test User",
        "username": "test_user",
        "phone_number": "0712345678",
        "password": "a-secure-password-123",
    }
    values.update(overrides)
    return RegistrationCreate(**values)


def get_outbox_entry(
    db_session: Session,
    challenge: VerificationChallenge,
) -> VerificationDeliveryOutbox:
    entry = db_session.scalar(
        select(VerificationDeliveryOutbox).where(
            VerificationDeliveryOutbox.challenge_id == challenge.id
        )
    )
    assert entry is not None
    return entry


def test_register_user_creates_pending_account(db_session: Session) -> None:
    registration = make_registration()

    user = register_user(db_session, registration)

    assert user.id is not None
    assert user.full_name == "Test User"
    assert user.username == "test_user"
    assert user.username_key == "test_user"
    assert user.phone_number == "+254712345678"
    assert user.email is None
    assert user.registration_verification_channel == "whatsapp"
    assert user.account_status == "pending_verification"
    assert user.phone_verified_at is None
    assert user.email_verified_at is None

    assert len(user.verification_challenges) == 1
    challenge = user.verification_challenges[0]
    assert challenge.channel == "whatsapp"
    assert challenge.destination == user.phone_number
    assert challenge.purpose == "registration"
    assert challenge.attempts == 0
    assert challenge.consumed_at is None
    assert challenge.invalidated_at is None


def test_register_user_persists_email_and_verification_channel(
    db_session: Session,
) -> None:
    registration = make_registration(
        email="Test.User@Example.com",
        verification_channel="email",
    )

    user = register_user(db_session, registration)

    assert user.email == "test.user@example.com"
    assert user.registration_verification_channel == "email"
    assert user.account_status == "pending_verification"
    assert user.email_verified_at is None
    assert user.phone_verified_at is None

    challenge = user.verification_challenges[0]
    assert challenge.channel == "email"
    assert challenge.destination == user.email


def test_register_user_persists_whatsapp_channel_with_email(
    db_session: Session,
) -> None:
    registration = make_registration(
        email="test.user@example.com",
        verification_channel="whatsapp",
    )

    user = register_user(db_session, registration)

    assert user.email == "test.user@example.com"
    assert user.registration_verification_channel == "whatsapp"

    challenge = user.verification_challenges[0]
    assert challenge.channel == "whatsapp"
    assert challenge.destination == user.phone_number


def test_register_user_hashes_password(db_session: Session) -> None:
    registration = make_registration(password="a-secure-password-123")

    user = register_user(db_session, registration)

    assert user.password_hash != registration.password
    assert verify_password(registration.password, user.password_hash)


def test_register_user_does_not_create_roles_or_sessions(
    db_session: Session,
) -> None:
    user = register_user(db_session, make_registration())

    assert user.roles == []
    assert user.sessions == []
    assert len(user.verification_challenges) == 1


def test_register_user_normalizes_username_key(
    db_session: Session,
) -> None:
    registration = make_registration(username="Test.User")

    user = register_user(db_session, registration)

    assert user.username == "Test.User"
    assert user.username_key == "test.user"


@pytest.mark.parametrize(
    ("email", "channel", "destination"),
    [
        (None, "whatsapp", "+254712345678"),
        ("test.user@example.com", "whatsapp", "+254712345678"),
        ("test.user@example.com", "email", "test.user@example.com"),
    ],
)
def test_registration_creates_encrypted_delivery_outbox_entry(
    db_session: Session,
    email: str | None,
    channel: str,
    destination: str,
) -> None:
    registration = make_registration(
        email=email,
        verification_channel=channel if email is not None else None,
    )

    user = register_user(db_session, registration)
    challenge = user.verification_challenges[0]
    outbox_entry = get_outbox_entry(db_session, challenge)

    assert outbox_entry.status == "queued"
    assert outbox_entry.attempt_count == 0
    assert outbox_entry.claimed_at is None
    assert outbox_entry.submitted_at is None
    assert outbox_entry.last_error is None
    assert outbox_entry.encrypted_payload is not None
    assert destination == challenge.destination

    encryption_key = settings.verification_delivery_encryption_key
    assert encryption_key is not None

    payload_bytes = decrypt_verification_payload(
        encryption_key=encryption_key.get_secret_value(),
        encrypted_payload=outbox_entry.encrypted_payload,
    )
    payload = json.loads(payload_bytes)

    assert payload["challenge_id"] == str(challenge.id)
    assert payload["user_id"] == str(user.id)
    assert payload["channel"] == channel
    assert payload["destination"] == destination

    code = payload["code"]
    assert isinstance(code, str)
    assert len(code) == 6
    assert code.isascii()
    assert code.isdigit()
    assert code not in challenge.code_hash

    assert verify_verification_code(
        secret_key=settings.auth_secret_key.get_secret_value(),
        expected_hash=challenge.code_hash,
        challenge_id=challenge.id,
        user_id=user.id,
        channel=channel,
        purpose="registration",
        destination=destination,
        code=code,
    )


def test_registration_outbox_does_not_store_plaintext_code(
    db_session: Session,
) -> None:
    user = register_user(db_session, make_registration())
    challenge = user.verification_challenges[0]
    outbox_entry = get_outbox_entry(db_session, challenge)

    assert outbox_entry.encrypted_payload is not None
    assert outbox_entry.encrypted_payload != challenge.code_hash
    assert len(challenge.code_hash) == 64

    encryption_key = settings.verification_delivery_encryption_key
    assert encryption_key is not None

    payload_bytes = decrypt_verification_payload(
        encryption_key=encryption_key.get_secret_value(),
        encrypted_payload=outbox_entry.encrypted_payload,
    )
    payload = json.loads(payload_bytes)

    assert payload["code"] not in challenge.code_hash
    assert payload["code"] not in outbox_entry.encrypted_payload


def test_registration_fails_closed_without_delivery_encryption_key(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.registration.settings.verification_delivery_encryption_key",
        None,
    )

    with pytest.raises(RegistrationConfigurationError):
        register_user(db_session, make_registration())

    user_count = db_session.scalar(select(func.count()).select_from(User))
    challenge_count = db_session.scalar(select(func.count()).select_from(VerificationChallenge))
    outbox_count = db_session.scalar(select(func.count()).select_from(VerificationDeliveryOutbox))

    assert user_count == 0
    assert challenge_count == 0
    assert outbox_count == 0


def test_register_user_rejects_duplicate_username(
    db_session: Session,
) -> None:
    register_user(db_session, make_registration())

    duplicate = make_registration(
        username="TEST_USER",
        phone_number="0112345678",
    )

    with pytest.raises(RegistrationConflictError):
        register_user(db_session, duplicate)


def test_register_user_rejects_duplicate_phone_number(
    db_session: Session,
) -> None:
    register_user(db_session, make_registration())

    duplicate = make_registration(
        username="another_user",
        phone_number="+254 712 345 678",
    )

    with pytest.raises(RegistrationConflictError):
        register_user(db_session, duplicate)


def test_register_user_rejects_duplicate_email_case_insensitively(
    db_session: Session,
) -> None:
    register_user(
        db_session,
        make_registration(
            email="test.user@example.com",
            verification_channel="email",
        ),
    )

    duplicate = make_registration(
        username="another_user",
        phone_number="0112345678",
        email="TEST.USER@EXAMPLE.COM",
        verification_channel="whatsapp",
    )

    with pytest.raises(RegistrationConflictError):
        register_user(db_session, duplicate)


def test_register_user_uses_generic_duplicate_error(
    db_session: Session,
) -> None:
    register_user(db_session, make_registration())

    duplicate = make_registration(
        username="test_user",
        phone_number="0712345678",
    )

    with pytest.raises(
        RegistrationConflictError,
        match="An account with these details already exists.",
    ):
        register_user(db_session, duplicate)


def test_register_user_does_not_store_plaintext_password(
    db_session: Session,
) -> None:
    password = "a-secure-password-123"

    user = register_user(
        db_session,
        make_registration(password=password),
    )

    assert password not in user.password_hash


def test_registration_does_not_commit_transaction(
    db_session: Session,
) -> None:
    register_user(db_session, make_registration())

    user_count = db_session.scalar(select(func.count()).select_from(User))
    challenge_count = db_session.scalar(select(func.count()).select_from(VerificationChallenge))
    outbox_count = db_session.scalar(select(func.count()).select_from(VerificationDeliveryOutbox))

    assert user_count == 1
    assert challenge_count == 1
    assert outbox_count == 1
