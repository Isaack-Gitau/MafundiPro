from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies.database import get_auth_db, get_db
from app.core.config import settings
from app.core.security import hash_password
from app.main import app
from app.models.identity import User
from app.models.worker import WorkerProfile
from app.models.worker_subscription import (
    WorkerSubscription,
    WorkerSubscriptionPayment,
    WorkerSubscriptionPeriod,
)
from app.models.worker_subscription_refund import WorkerSubscriptionRefund
from app.services.workers import _has_active_worker_subscription

pytestmark = pytest.mark.asyncio


@pytest.fixture
def test_database():
    """Provide a rollback-isolated connection to the PostgreSQL test database."""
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
    """Provide a session for preparing test accounts."""
    with test_database() as session:
        yield session


@pytest_asyncio.fixture
async def client(test_database) -> AsyncIterator[AsyncClient]:
    """Provide an HTTP client using the isolated PostgreSQL test database."""
    previous_overrides = app.dependency_overrides.copy()

    def override_get_db() -> Generator[Session]:
        with test_database() as session:
            yield session

    def override_get_auth_db() -> Generator[Session]:
        with test_database() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_auth_db] = override_get_auth_db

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


@pytest.fixture(scope="session")
def valid_password_hash() -> str:
    """Reuse one Argon2id hash across integration tests."""
    return hash_password("Correct-Horse-Battery-2026!")


def grant_worker_subscription(
    db: Session,
    user: User,
    *,
    ends_at: datetime | None = None,
) -> None:
    """Grant a subscription period with immutable test dates."""
    now = datetime.now(UTC)
    period_end = ends_at or (now + timedelta(days=30))
    starts_at = period_end - timedelta(days=30)

    subscription = WorkerSubscription(
        user_id=user.id,
        paid_through_at=period_end,
        created_at=starts_at,
    )
    db.add(subscription)
    db.flush()

    payment = WorkerSubscriptionPayment(
        user_id=user.id,
        provider="test",
        provider_environment="sandbox",
        idempotency_key=f"test-worker-sub-{uuid4().hex}",
        amount=Decimal("50.00"),
        currency_code="KES",
        subscription_duration_days=30,
        grace_period_days=2,
        status="succeeded",
        payer_phone=user.phone_number,
        verified_at=starts_at,
    )
    db.add(payment)
    db.flush()

    period = WorkerSubscriptionPeriod(
        subscription_id=subscription.id,
        user_id=user.id,
        payment_id=payment.id,
        starts_at=starts_at,
        ends_at=period_end,
        grace_period_days=2,
        granted_at=starts_at,
    )
    db.add(period)
    db.flush()


def create_user(
    db: Session,
    password_hash: str,
    *,
    with_subscription: bool = True,
    subscription_ends_at: datetime | None = None,
) -> User:
    """Create an active, phone-verified test account."""
    username = f"worker_{uuid4().hex[:12]}"

    user = User(
        full_name="Worker API Test Account",
        username=username,
        username_key=username.casefold(),
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash=password_hash,
        account_status="active",
        phone_verified_at=datetime.now(UTC),
    )

    db.add(user)
    db.flush()

    if with_subscription:
        grant_worker_subscription(
            db,
            user,
            ends_at=subscription_ends_at,
        )

    return user


async def login_user(client: AsyncClient, username: str) -> str:
    """Authenticate a test account and return its CSRF token."""
    response = await client.post(
        "/api/v1/auth/login",
        json={
            "username": username,
            "password": "Correct-Horse-Battery-2026!",
        },
    )

    assert response.status_code == 200
    return response.json()["csrf_token"]


async def test_create_worker_profile_requires_authentication(
    client: AsyncClient,
) -> None:
    response = await client.post("/api/v1/workers/me")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"


async def test_get_worker_profile_requires_authentication(
    client: AsyncClient,
) -> None:
    response = await client.get("/api/v1/workers/me")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"


async def test_get_worker_profile_returns_not_found_when_missing(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    await login_user(client, user.username)

    response = await client.get("/api/v1/workers/me")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "WORKER_PROFILE_NOT_FOUND"

    assert (
        db_session.scalar(select(WorkerProfile.id).where(WorkerProfile.user_id == user.id)) is None
    )


async def test_create_worker_profile_initializes_defaults(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    response = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 201
    assert response.headers.get("X-Request-ID")

    data = response.json()

    assert data["user_id"] == str(user.id)
    assert data["display_name"] == user.full_name
    assert data["bio"] is None
    assert data["service_description"] is None
    assert data["experience_years"] is None
    assert data["availability"] == "unavailable"
    assert data["id"]
    assert data["created_at"]
    assert data["updated_at"]

    sensitive_fields = {
        "password",
        "password_hash",
        "username_key",
        "sessions",
        "verification_challenges",
        "token",
        "token_hash",
        "csrf_token",
    }

    assert sensitive_fields.isdisjoint(data.keys())


async def test_create_worker_profile_requires_csrf_token(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    await login_user(client, user.username)

    response = await client.post("/api/v1/workers/me")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "INVALID_CSRF_TOKEN"


async def test_create_worker_profile_rejects_duplicate(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    first = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert first.status_code == 201

    duplicate = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "WORKER_PROFILE_EXISTS"


async def test_get_worker_profile_returns_created_profile(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert created.status_code == 201

    response = await client.get("/api/v1/workers/me")

    assert response.status_code == 200
    assert response.json() == created.json()


async def test_worker_profile_endpoints_reject_untrusted_origin(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    get_response = await client.get(
        "/api/v1/workers/me",
        headers={"Origin": "https://untrusted.example"},
    )

    post_response = await client.post(
        "/api/v1/workers/me",
        headers={
            "Origin": "https://untrusted.example",
            "X-CSRF-Token": csrf_token,
        },
    )

    assert get_response.status_code == 403
    assert get_response.json()["error"]["code"] == "UNTRUSTED_ORIGIN"

    assert post_response.status_code == 403
    assert post_response.json()["error"]["code"] == "UNTRUSTED_ORIGIN"


async def test_update_worker_profile_requires_authentication(
    client: AsyncClient,
) -> None:
    response = await client.patch(
        "/api/v1/workers/me",
        json={"display_name": "Updated Worker"},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"


async def test_update_worker_profile_requires_csrf_token(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    await login_user(client, user.username)

    response = await client.patch(
        "/api/v1/workers/me",
        json={"display_name": "Updated Worker"},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "INVALID_CSRF_TOKEN"


async def test_update_worker_profile_returns_not_found_when_missing(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={"display_name": "Updated Worker"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "WORKER_PROFILE_NOT_FOUND"


async def test_update_worker_profile_changes_supplied_fields_only(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={
            "display_name": "  Updated Worker  ",
            "bio": "  Experienced professional  ",
            "experience_years": 5,
            "availability": "available",
        },
    )

    assert response.status_code == 200

    data = response.json()
    assert data["display_name"] == "Updated Worker"
    assert data["bio"] == "Experienced professional"
    assert data["experience_years"] == 5
    assert data["availability"] == "available"
    assert data["service_description"] is None
    assert data["user_id"] == str(user.id)


async def test_update_worker_profile_can_clear_optional_fields(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    updated = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={
            "bio": "A worker biography",
            "service_description": "Professional services",
            "experience_years": 3,
        },
    )
    assert updated.status_code == 200

    response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={
            "bio": None,
            "service_description": None,
            "experience_years": None,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["bio"] is None
    assert data["service_description"] is None
    assert data["experience_years"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"display_name": None},
        {"display_name": "   "},
        {"display_name": "A" * 121},
        {"availability": None},
        {"availability": "sleeping"},
        {"experience_years": -1},
        {"experience_years": 2.5},
        {"experience_years": "5"},
        {"unknown_field": "not allowed"},
    ],
)
async def test_update_worker_profile_rejects_invalid_payloads(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
    payload: dict[str, object],
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json=payload,
    )

    assert response.status_code == 422


async def test_update_worker_profile_rejects_untrusted_origin(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    response = await client.patch(
        "/api/v1/workers/me",
        headers={
            "Origin": "https://untrusted.example",
            "X-CSRF-Token": csrf_token,
        },
        json={"display_name": "Updated Worker"},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "UNTRUSTED_ORIGIN"


async def test_email_verified_user_can_create_worker_profile(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    username = f"worker_email_{uuid4().hex[:12]}"
    verified_at = datetime.now(UTC)

    user = User(
        full_name="Email Verified Worker",
        username=username,
        username_key=username.casefold(),
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        email=f"{username}@example.com",
        password_hash=valid_password_hash,
        account_status="active",
        phone_verified_at=None,
        email_verified_at=verified_at,
    )
    db_session.add(user)
    db_session.flush()
    grant_worker_subscription(db_session, user)

    csrf_token = await login_user(client, user.username)

    account_response = await client.get("/api/v1/users/me")

    assert account_response.status_code == 200
    account_data = account_response.json()
    assert account_data["email"] == user.email
    assert account_data["phone_verified_at"] is None
    assert account_data["email_verified_at"] is not None

    response = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 201
    assert response.json()["id"] is not None

    profile = db_session.scalar(select(WorkerProfile).where(WorkerProfile.user_id == user.id))
    assert profile is not None


async def test_existing_worker_profile_remains_accessible_with_email_verification(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    user.phone_verified_at = None
    user.email = f"{user.username}@example.com"
    user.email_verified_at = datetime.now(UTC)
    db_session.flush()

    get_response = await client.get("/api/v1/workers/me")

    assert get_response.status_code == 200

    update_response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={"bio": "Email verification is sufficient"},
    )

    assert update_response.status_code == 200
    assert update_response.json()["bio"] == "Email verification is sufficient"


async def test_create_worker_profile_requires_active_subscription(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(
        db_session,
        valid_password_hash,
        with_subscription=False,
    )
    csrf_token = await login_user(client, user.username)

    response = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "WORKER_SUBSCRIPTION_REQUIRED"
    assert db_session.scalar(select(WorkerProfile).where(WorkerProfile.user_id == user.id)) is None


async def test_create_worker_profile_allows_subscription_grace_period(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(
        db_session,
        valid_password_hash,
        subscription_ends_at=datetime.now(UTC) - timedelta(days=1),
    )

    csrf_token = await login_user(client, user.username)

    response = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 201


async def test_create_worker_profile_rejects_expired_subscription(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    user = create_user(
        db_session,
        valid_password_hash,
        subscription_ends_at=datetime.now(UTC) - timedelta(days=3),
    )

    csrf_token = await login_user(client, user.username)

    response = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "WORKER_SUBSCRIPTION_REQUIRED"
    assert db_session.scalar(select(WorkerProfile).where(WorkerProfile.user_id == user.id)) is None


async def test_existing_worker_profile_remains_accessible_after_subscription_expiry(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = create_user(db_session, valid_password_hash)

    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    period = db_session.scalar(
        select(WorkerSubscriptionPeriod).where(WorkerSubscriptionPeriod.user_id == user.id)
    )
    assert period is not None

    expiry_boundary = period.ends_at + timedelta(days=period.grace_period_days)

    class ExpiredSubscriptionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return expiry_boundary

    monkeypatch.setattr(
        "app.services.workers.datetime",
        ExpiredSubscriptionClock,
    )

    assert not _has_active_worker_subscription(db_session, user.id)

    get_response = await client.get("/api/v1/workers/me")
    assert get_response.status_code == 200

    update_response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={"bio": "Profile remains manageable after expiry"},
    )

    assert update_response.status_code == 200
    assert update_response.json()["bio"] == ("Profile remains manageable after expiry")


async def test_worker_profile_creation_requires_phone_or_email_verification(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    import pytest

    from app.services.account_eligibility import (
        AccountNotEligibleError,
        VerificationRequiredError,
        require_verified_account,
    )
    from app.services.workers import create_worker_profile

    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    user.phone_verified_at = None
    user.email_verified_at = None
    db_session.flush()

    response = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_SESSION"
    assert db_session.scalar(select(WorkerProfile).where(WorkerProfile.user_id == user.id)) is None

    with pytest.raises(VerificationRequiredError):
        create_worker_profile(db_session, user.id)

    with pytest.raises(VerificationRequiredError):
        require_verified_account(db_session, user.id)

    user.phone_verified_at = datetime.now(UTC)
    user.account_status = "suspended"
    db_session.flush()

    with pytest.raises(AccountNotEligibleError):
        require_verified_account(db_session, user.id)


async def test_existing_worker_profile_requires_phone_or_email_verification(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    import pytest

    from app.services.account_eligibility import VerificationRequiredError
    from app.services.workers import get_worker_profile

    user = create_user(db_session, valid_password_hash)
    csrf_token = await login_user(client, user.username)

    created = await client.post(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert created.status_code == 201

    user.phone_verified_at = None
    user.email_verified_at = None
    db_session.flush()

    get_response = await client.get("/api/v1/workers/me")

    assert get_response.status_code == 401
    assert get_response.json()["error"]["code"] == "INVALID_SESSION"

    update_response = await client.patch(
        "/api/v1/workers/me",
        headers={"X-CSRF-Token": csrf_token},
        json={"bio": "This update must be rejected"},
    )

    assert update_response.status_code == 401
    assert update_response.json()["error"]["code"] == "INVALID_SESSION"

    with pytest.raises(VerificationRequiredError):
        get_worker_profile(db_session, user.id)


@pytest.mark.parametrize(
    ("refund_status", "refund_details", "expected_active"),
    [
        pytest.param("pending", {}, False, id="pending-refund"),
        pytest.param(
            "paid_out",
            {
                "payout_reference": "MANUAL-PAYOUT-TEST",
                "paid_out_at": datetime.now(UTC),
                "paid_out_by_user_id": "USE_USER_ID",
            },
            False,
            id="paid-out-refund",
        ),
        pytest.param(
            "cancelled",
            {
                "cancellation_reason": "Payout was not completed.",
                "cancelled_at": datetime.now(UTC),
                "cancelled_by_user_id": "USE_USER_ID",
            },
            True,
            id="cancelled-refund",
        ),
    ],
)
async def test_worker_subscription_entitlement_respects_refund_status(
    db_session: Session,
    valid_password_hash: str,
    refund_status: str,
    refund_details: dict,
    expected_active: bool,
) -> None:
    user = create_user(db_session, valid_password_hash)

    period = db_session.scalar(
        select(WorkerSubscriptionPeriod).where(WorkerSubscriptionPeriod.user_id == user.id)
    )
    assert period is not None

    payment = db_session.get(WorkerSubscriptionPayment, period.payment_id)
    assert payment is not None

    resolved_details = {
        key: user.id if value == "USE_USER_ID" else value for key, value in refund_details.items()
    }

    db_session.add(
        WorkerSubscriptionRefund(
            period_id=period.id,
            payment_id=payment.id,
            user_id=user.id,
            amount=payment.amount,
            currency_code=payment.currency_code,
            reason="Subscription refund entitlement regression test.",
            status=refund_status,
            initiated_by_user_id=user.id,
            **resolved_details,
        )
    )
    db_session.flush()

    assert _has_active_worker_subscription(db_session, user.id) is expected_active
