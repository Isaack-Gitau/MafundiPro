import json
from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies.database import get_db
from app.core.config import settings
from app.core.verification_security import decrypt_verification_payload
from app.main import app
from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def test_database():
    engine = create_engine(
        settings.database_url.set(database="mafundipro_test"),
        pool_pre_ping=True,
    )
    connection = engine.connect()
    outer_transaction = connection.begin()

    factory = sessionmaker(
        bind=connection,
        autoflush=False,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    try:
        yield factory
    finally:
        outer_transaction.rollback()
        connection.close()
        engine.dispose()


@pytest.fixture
def db_session(test_database) -> Generator[Session]:
    with test_database() as session:
        yield session


@pytest_asyncio.fixture
async def client(test_database) -> AsyncIterator[AsyncClient]:
    previous_overrides = app.dependency_overrides.copy()

    def override_get_db() -> Generator[Session]:
        with test_database() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    try:
        transport = ASGITransport(
            app=app,
            client=("127.0.0.1", 12345),
        )

        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


async def create_registration(
    client: AsyncClient,
    db: Session,
    *,
    channel: str = "whatsapp",
) -> tuple[User, VerificationChallenge, VerificationDeliveryOutbox, str]:
    marker = uuid4().hex[:12]
    phone_suffix = str(uuid4().int % 100_000_000).zfill(8)

    registration = {
        "full_name": "Verification API Test",
        "username": f"verifyapi_{marker}",
        "phone_number": f"07{phone_suffix}",
        "password": "a-secure-password-123",
    }

    if channel == "email":
        registration["email"] = f"{marker}@example.com"
        registration["verification_channel"] = "email"

    response = await client.post(
        "/api/v1/auth/register",
        json=registration,
    )
    assert response.status_code == 201, response.text

    user = db.get(User, UUID(response.json()["id"]))
    assert user is not None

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
    assert outbox.encrypted_payload is not None

    encryption_setting = settings.verification_delivery_encryption_key
    assert encryption_setting is not None

    payload = json.loads(
        decrypt_verification_payload(
            encryption_key=encryption_setting.get_secret_value(),
            encrypted_payload=outbox.encrypted_payload,
        )
    )

    return user, challenge, outbox, payload["code"]


def mark_delivery_submitted(
    outbox: VerificationDeliveryOutbox,
) -> None:
    outbox.status = "submitted"
    outbox.encrypted_payload = None
    outbox.claimed_at = None
    outbox.submitted_at = datetime.now(UTC)
    outbox.last_error = None


@pytest.mark.parametrize("channel", ["whatsapp", "email"])
async def test_registration_verification_activates_account_without_creating_session(
    client: AsyncClient,
    db_session: Session,
    channel: str,
) -> None:
    user, challenge, outbox, code = await create_registration(
        client,
        db_session,
        channel=channel,
    )

    mark_delivery_submitted(outbox)
    db_session.commit()

    response = await client.post(
        "/api/v1/auth/verify-registration",
        json={
            "challenge_id": str(challenge.id),
            "code": code,
        },
    )

    assert response.status_code == 200, response.text

    data = response.json()

    assert data["id"] == str(user.id)
    assert data["account_status"] == "active"
    assert data["registration_verification_channel"] == channel

    if channel == "whatsapp":
        assert data["phone_verified_at"] is not None
        assert data["email_verified_at"] is None
    else:
        assert data["email_verified_at"] is not None
        assert data["phone_verified_at"] is None

    db_session.refresh(user)
    db_session.refresh(challenge)
    db_session.refresh(outbox)

    assert challenge.consumed_at is not None
    assert outbox.status == "submitted"

    assert settings.session_cookie_name not in response.cookies
    assert settings.csrf_cookie_name not in response.cookies


async def test_registration_verification_rejects_incorrect_code(
    client: AsyncClient,
    db_session: Session,
) -> None:
    user, challenge, outbox, correct_code = await create_registration(
        client,
        db_session,
    )

    mark_delivery_submitted(outbox)
    db_session.commit()

    wrong_code = "000000" if correct_code != "000000" else "000001"

    response = await client.post(
        "/api/v1/auth/verify-registration",
        json={
            "challenge_id": str(challenge.id),
            "code": wrong_code,
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_VERIFICATION"

    db_session.refresh(user)
    db_session.refresh(challenge)

    assert user.account_status == "pending_verification"
    assert challenge.attempts == 1
    assert challenge.consumed_at is None


async def test_registration_verification_rate_limits_repeated_failures(
    client: AsyncClient,
    db_session: Session,
) -> None:
    user, challenge, outbox, correct_code = await create_registration(
        client,
        db_session,
    )

    mark_delivery_submitted(outbox)
    db_session.commit()

    wrong_code = "000000" if correct_code != "000000" else "000001"

    for _ in range(settings.verification_rate_limit_challenge_ip_attempts):
        response = await client.post(
            "/api/v1/auth/verify-registration",
            json={
                "challenge_id": str(challenge.id),
                "code": wrong_code,
            },
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_VERIFICATION"

    limited_response = await client.post(
        "/api/v1/auth/verify-registration",
        json={
            "challenge_id": str(challenge.id),
            "code": correct_code,
        },
    )

    assert limited_response.status_code == 429
    assert limited_response.json()["error"]["code"] == "VERIFICATION_RATE_LIMITED"
    assert int(limited_response.headers["Retry-After"]) > 0

    db_session.refresh(user)
    db_session.refresh(challenge)

    assert user.account_status == "pending_verification"
    assert challenge.consumed_at is None


async def test_registration_verification_rejects_untrusted_origin(
    client: AsyncClient,
) -> None:
    response = await client.post(
        "/api/v1/auth/verify-registration",
        json={
            "challenge_id": str(uuid4()),
            "code": "123456",
        },
        headers={"Origin": "https://untrusted.example"},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "UNTRUSTED_ORIGIN"
