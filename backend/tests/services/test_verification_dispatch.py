from collections.abc import Callable, Generator
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.verification_security import encrypt_verification_payload
from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)
from app.schemas.auth import RegistrationCreate
from app.services.registration import register_user
from app.services.verification_delivery_providers import (
    VerificationDeliveryAccepted,
    VerificationDeliveryRejected,
)
from app.services.verification_dispatch import (
    dispatch_one_verification_delivery,
)


class FakeVerificationProvider:
    def __init__(self, outcome: str = "accepted") -> None:
        self.outcome = outcome
        self.whatsapp_calls: list[tuple[str, str]] = []
        self.email_calls: list[tuple[str, str]] = []

    def send_whatsapp(
        self,
        *,
        destination: str,
        code: str,
    ) -> VerificationDeliveryAccepted:
        self.whatsapp_calls.append((destination, code))
        return self._result()

    def send_email(
        self,
        *,
        destination: str,
        code: str,
    ) -> VerificationDeliveryAccepted:
        self.email_calls.append((destination, code))
        return self._result()

    def _result(self):
        if self.outcome == "rejected":
            raise VerificationDeliveryRejected("Sensitive provider response")
        if self.outcome == "exception":
            raise RuntimeError("Sensitive destination and code in provider response")
        if self.outcome == "malformed":
            return object()
        return VerificationDeliveryAccepted(provider_reference="provider-ref")


@pytest.fixture
def session_factory() -> Generator[Callable[[], Session]]:
    engine = create_engine(
        settings.database_url.set(database="mafundipro_test"),
        pool_pre_ping=True,
    )
    try:
        with engine.connect() as connection:
            transaction = connection.begin()

            def factory() -> Session:
                return Session(
                    bind=connection,
                    autoflush=False,
                    expire_on_commit=False,
                    join_transaction_mode="create_savepoint",
                )

            try:
                yield factory
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def configure_delivery_encryption_key(monkeypatch):
    monkeypatch.setattr(
        settings,
        "verification_delivery_encryption_key",
        SecretStr(Fernet.generate_key().decode("ascii")),
    )


def create_registration(
    session_factory: Callable[[], Session],
    *,
    channel: str = "whatsapp",
) -> tuple[User, VerificationChallenge, VerificationDeliveryOutbox]:
    unique = uuid4().hex[:12]
    values = {
        "full_name": "Verification Dispatcher Test",
        "username": f"dispatch_{unique}",
        "phone_number": f"07{uuid4().int % 100_000_000:08d}",
        "password": "a-secure-password-123",
    }
    if channel == "email":
        values["email"] = f"{unique}@example.com"
        values["verification_channel"] = "email"

    with session_factory() as db:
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
        db.commit()

        return user, challenge, outbox


def get_outbox(
    session_factory: Callable[[], Session],
    outbox_id,
) -> VerificationDeliveryOutbox:
    with session_factory() as db:
        outbox = db.get(VerificationDeliveryOutbox, outbox_id)
        assert outbox is not None
        db.expunge(outbox)
        return outbox


@pytest.mark.parametrize("channel", ["whatsapp", "email"])
def test_dispatch_sends_on_selected_channel_and_records_acceptance(
    session_factory: Callable[[], Session],
    channel: str,
) -> None:
    user, _, outbox = create_registration(session_factory, channel=channel)
    provider = FakeVerificationProvider()

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    saved = get_outbox(session_factory, outbox.id)

    assert outcome == "submitted"
    assert saved.status == "submitted"
    assert saved.submitted_at is not None
    assert saved.encrypted_payload is None
    assert saved.claimed_at is None

    if channel == "whatsapp":
        assert len(provider.whatsapp_calls) == 1
        assert provider.whatsapp_calls[0][0] == user.phone_number
        assert provider.email_calls == []
    else:
        assert len(provider.email_calls) == 1
        assert provider.email_calls[0][0] == user.email
        assert provider.whatsapp_calls == []

    delivered_code = (
        provider.whatsapp_calls[0][1] if channel == "whatsapp" else provider.email_calls[0][1]
    )
    assert len(delivered_code) == 6
    assert delivered_code.isascii()
    assert delivered_code.isdigit()


def test_missing_provider_leaves_queued_delivery_untouched(
    session_factory: Callable[[], Session],
) -> None:
    _, _, outbox = create_registration(session_factory)

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=None,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "provider_unavailable"
    assert saved.status == "queued"
    assert saved.attempt_count == 0
    assert saved.encrypted_payload is not None


def test_missing_encryption_key_leaves_queued_delivery_untouched(
    session_factory: Callable[[], Session],
) -> None:
    _, _, outbox = create_registration(session_factory)
    provider = FakeVerificationProvider()

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=None,
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "provider_unavailable"
    assert saved.status == "queued"
    assert saved.attempt_count == 0
    assert provider.whatsapp_calls == []


def test_definite_provider_rejection_marks_delivery_failed(
    session_factory: Callable[[], Session],
) -> None:
    _, _, outbox = create_registration(session_factory)
    provider = FakeVerificationProvider(outcome="rejected")

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "failed"
    assert saved.status == "failed"
    assert saved.last_error == "provider_rejected"
    assert saved.encrypted_payload is None
    assert saved.claimed_at is None


@pytest.mark.parametrize("provider_outcome", ["exception", "malformed"])
def test_ambiguous_provider_outcome_is_quarantined(
    session_factory: Callable[[], Session],
    provider_outcome: str,
) -> None:
    _, _, outbox = create_registration(session_factory)
    provider = FakeVerificationProvider(outcome=provider_outcome)

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "uncertain"
    assert saved.status == "uncertain"
    assert saved.encrypted_payload is None
    assert saved.claimed_at is None
    assert "Sensitive" not in (saved.last_error or "")
    assert "destination" not in (saved.last_error or "")
    assert "code" not in (saved.last_error or "")


def test_invalid_payload_is_failed_without_provider_call(
    session_factory: Callable[[], Session],
) -> None:
    _, _, outbox = create_registration(session_factory)
    encryption_key = settings.verification_delivery_encryption_key.get_secret_value()

    with session_factory() as db:
        current = db.get(VerificationDeliveryOutbox, outbox.id)
        assert current is not None
        current.encrypted_payload = encrypt_verification_payload(
            encryption_key=encryption_key,
            payload=b'{"invalid":"payload"}',
        )
        db.commit()

    provider = FakeVerificationProvider()
    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=encryption_key,
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "failed"
    assert saved.status == "failed"
    assert saved.last_error == "invalid_payload"
    assert saved.encrypted_payload is None
    assert provider.whatsapp_calls == []
    assert provider.email_calls == []


def test_claim_representation_does_not_expose_destination_or_ciphertext(
    session_factory: Callable[[], Session],
) -> None:
    user, _, outbox = create_registration(session_factory)

    with session_factory() as db:
        from app.services.verification_delivery import (
            claim_next_verification_delivery,
        )

        claim = claim_next_verification_delivery(db)
        assert claim is not None
        representation = repr(claim)

        assert user.phone_number not in representation
        assert claim.encrypted_payload not in representation
        db.rollback()

    assert outbox.encrypted_payload is not None


def test_stale_rejection_claim_is_not_reported_as_failed(
    session_factory: Callable[[], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, outbox = create_registration(session_factory)
    provider = FakeVerificationProvider(outcome="rejected")

    monkeypatch.setattr(
        "app.services.verification_dispatch._record_rejection",
        lambda *_args: False,
    )

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "uncertain"
    assert saved.status == "processing"


def test_stale_pre_delivery_failure_is_not_reported_as_failed(
    session_factory: Callable[[], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, outbox = create_registration(session_factory)
    encryption_key = settings.verification_delivery_encryption_key.get_secret_value()

    with session_factory() as db:
        current = db.get(VerificationDeliveryOutbox, outbox.id)
        assert current is not None
        current.encrypted_payload = encrypt_verification_payload(
            encryption_key=encryption_key,
            payload=b'{"invalid":"payload"}',
        )
        db.commit()

    monkeypatch.setattr(
        "app.services.verification_dispatch._record_failure",
        lambda *_args, **_kwargs: False,
    )

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=FakeVerificationProvider(),
        encryption_key=encryption_key,
    )

    saved = get_outbox(session_factory, outbox.id)
    assert outcome == "uncertain"
    assert saved.status == "processing"


def test_stale_success_claim_is_not_reported_as_submitted_or_retried(
    session_factory: Callable[[], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, outbox = create_registration(session_factory)
    provider = FakeVerificationProvider()

    monkeypatch.setattr(
        "app.services.verification_dispatch._record_success",
        lambda *_args: False,
    )

    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    saved = get_outbox(session_factory, outbox.id)

    assert outcome == "uncertain"
    assert saved.status == "processing"
    assert saved.encrypted_payload is not None
    assert len(provider.whatsapp_calls) == 1

    # A second dispatcher cannot claim the in-progress delivery again.
    second_outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    assert second_outcome == "empty"
    assert len(provider.whatsapp_calls) == 1


def test_success_persistence_exception_does_not_retry_accepted_delivery(
    session_factory: Callable[[], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, outbox = create_registration(session_factory)
    provider = FakeVerificationProvider()

    def fail_recording_success(*_args) -> bool:
        raise RuntimeError("Simulated database persistence failure")

    monkeypatch.setattr(
        "app.services.verification_dispatch._record_success",
        fail_recording_success,
    )

    with pytest.raises(RuntimeError, match="Simulated database persistence failure"):
        dispatch_one_verification_delivery(
            session_factory=session_factory,
            provider=provider,
            encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
        )

    saved = get_outbox(session_factory, outbox.id)

    assert saved.status == "processing"
    assert saved.encrypted_payload is not None
    assert len(provider.whatsapp_calls) == 1

    # The processing row is not eligible for another dispatch.
    outcome = dispatch_one_verification_delivery(
        session_factory=session_factory,
        provider=provider,
        encryption_key=settings.verification_delivery_encryption_key.get_secret_value(),
    )

    assert outcome == "empty"
    assert len(provider.whatsapp_calls) == 1
