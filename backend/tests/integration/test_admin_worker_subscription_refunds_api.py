from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies.database import get_auth_db, get_db
from app.core.config import settings
from app.core.security import hash_password
from app.main import app
from app.models.identity import User, UserRole
from app.models.worker_subscription import WorkerSubscriptionPeriod
from app.services.payment_providers import FakePaymentProvider
from app.services.worker_subscription_callbacks import (
    grant_verified_worker_subscription,
)
from app.services.worker_subscription_payments import (
    initiate_worker_subscription_payment,
)
from app.services.workers import _has_active_worker_subscription

pytestmark = pytest.mark.asyncio

BASE_URL = "/api/v1/admin/worker-subscription-refunds"
TEST_PASSWORD = "Correct-Horse-Battery-2026!"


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
    return hash_password(TEST_PASSWORD)


def create_user(
    db: Session,
    password_hash: str,
    *,
    is_admin: bool,
) -> User:
    username = f"refund_api_{uuid4().hex[:12]}"

    user = User(
        full_name="Refund API Test User",
        username=username,
        username_key=username.casefold(),
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash=password_hash,
        account_status="active",
        phone_verified_at=datetime.now(UTC),
    )

    if is_admin:
        user.roles.append(UserRole(role="admin"))

    db.add(user)
    db.commit()
    return user


async def login_user(
    client: AsyncClient,
    db: Session,
    password_hash: str,
    *,
    is_admin: bool,
) -> str:
    user = create_user(db, password_hash, is_admin=is_admin)

    response = await client.post(
        "/api/v1/auth/login",
        json={
            "username": user.username,
            "password": TEST_PASSWORD,
        },
    )

    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def csrf_headers(token: str) -> dict[str, str]:
    return {"X-CSRF-Token": token}


def create_future_subscription_period(
    db: Session,
    *,
    starts_in_days: int = 5,
) -> tuple[User, WorkerSubscriptionPeriod]:
    worker = create_user(
        db,
        hash_password("Worker-Test-Password-2026!"),
        is_admin=False,
    )

    starts_at = datetime.now(UTC) + timedelta(days=starts_in_days)
    payment, created = initiate_worker_subscription_payment(
        db,
        worker.id,
        payer_phone="0712345678",
        idempotency_key=f"refund-api-{uuid4().hex}",
        provider=FakePaymentProvider(),
    )

    assert created is True

    granted = grant_verified_worker_subscription(
        db,
        payment,
        f"REFUNDAPI{uuid4().hex[:12].upper()}",
        starts_at,
    )
    assert granted is True

    period = (
        db.query(WorkerSubscriptionPeriod)
        .filter(WorkerSubscriptionPeriod.payment_id == payment.id)
        .one()
    )

    return worker, period


async def test_refund_list_requires_authentication(
    client: AsyncClient,
) -> None:
    response = await client.get(BASE_URL)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"


async def test_refund_endpoints_reject_authenticated_non_admin(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=False,
    )

    response = await client.get(BASE_URL)

    assert response.status_code == 403


async def test_create_refund_requires_csrf(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=True,
    )

    _, period = create_future_subscription_period(db_session)

    response = await client.post(
        BASE_URL,
        json={
            "period_id": str(period.id),
            "reason": "Worker requested cancellation.",
        },
    )

    assert response.status_code == 403


async def test_admin_can_create_and_list_pending_refund(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    csrf_token = await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=True,
    )
    worker, period = create_future_subscription_period(db_session)

    response = await client.post(
        BASE_URL,
        headers=csrf_headers(csrf_token),
        json={
            "period_id": str(period.id),
            "reason": " Worker requested cancellation before the period starts. ",
        },
    )

    assert response.status_code == 201, response.text
    refund = response.json()

    assert refund["period_id"] == str(period.id)
    assert refund["user_id"] == str(worker.id)
    assert refund["status"] == "pending"
    assert refund["reason"] == ("Worker requested cancellation before the period starts.")
    assert refund["initiated_by_user_id"]
    assert refund["payout_reference"] is None

    # A pending refund excludes the period even when its start time arrives.
    entitlement_check_time = period.starts_at + timedelta(seconds=1)
    assert (
        _has_active_worker_subscription(
            db_session,
            worker.id,
            now=entitlement_check_time,
        )
        is False
    )

    list_response = await client.get(
        BASE_URL,
        params={"status": "pending"},
    )

    assert list_response.status_code == 200
    returned = list_response.json()
    assert any(item["id"] == refund["id"] for item in returned)

    detail_response = await client.get(
        f"{BASE_URL}/{refund['id']}",
    )

    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == refund["id"]


async def test_admin_can_confirm_manual_payout(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    csrf_token = await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=True,
    )
    _, period = create_future_subscription_period(db_session)

    create_response = await client.post(
        BASE_URL,
        headers=csrf_headers(csrf_token),
        json={
            "period_id": str(period.id),
            "reason": "Approved refund request.",
        },
    )
    assert create_response.status_code == 201, create_response.text
    refund_id = create_response.json()["id"]

    payout_response = await client.post(
        f"{BASE_URL}/{refund_id}/payout",
        headers=csrf_headers(csrf_token),
        json={"payout_reference": "MANUAL-MPESA-REFUND-123"},
    )

    assert payout_response.status_code == 200, payout_response.text
    payout = payout_response.json()

    assert payout["status"] == "paid_out"
    assert payout["payout_reference"] == "MANUAL-MPESA-REFUND-123"
    assert payout["paid_out_at"] is not None
    assert payout["paid_out_by_user_id"] is not None


async def test_admin_can_cancel_pending_refund_and_restore_entitlement(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    csrf_token = await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=True,
    )
    worker, period = create_future_subscription_period(db_session)

    create_response = await client.post(
        BASE_URL,
        headers=csrf_headers(csrf_token),
        json={
            "period_id": str(period.id),
            "reason": "Worker requested a refund.",
        },
    )
    assert create_response.status_code == 201, create_response.text
    refund_id = create_response.json()["id"]

    entitlement_check_time = period.starts_at + timedelta(seconds=1)
    assert (
        _has_active_worker_subscription(
            db_session,
            worker.id,
            now=entitlement_check_time,
        )
        is False
    )

    cancel_response = await client.post(
        f"{BASE_URL}/{refund_id}/cancellation",
        headers=csrf_headers(csrf_token),
        json={
            "cancellation_reason": "Manual payout could not be completed.",
        },
    )

    assert cancel_response.status_code == 200, cancel_response.text
    cancelled = cancel_response.json()

    assert cancelled["status"] == "cancelled"
    assert cancelled["cancellation_reason"] == ("Manual payout could not be completed.")
    assert cancelled["cancelled_at"] is not None
    assert cancelled["cancelled_by_user_id"] is not None

    # Cancellation restores entitlement when the future period starts.
    assert (
        _has_active_worker_subscription(
            db_session,
            worker.id,
            now=entitlement_check_time,
        )
        is True
    )


async def test_duplicate_refund_request_returns_conflict(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    csrf_token = await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=True,
    )
    _, period = create_future_subscription_period(db_session)

    payload = {
        "period_id": str(period.id),
        "reason": "Refund request.",
    }

    first = await client.post(
        BASE_URL,
        headers=csrf_headers(csrf_token),
        json=payload,
    )
    assert first.status_code == 201, first.text

    second = await client.post(
        BASE_URL,
        headers=csrf_headers(csrf_token),
        json=payload,
    )

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "WORKER_SUBSCRIPTION_REFUND_CONFLICT"


async def test_unknown_refund_detail_returns_not_found(
    client: AsyncClient,
    db_session: Session,
    valid_password_hash: str,
) -> None:
    await login_user(
        client,
        db_session,
        valid_password_hash,
        is_admin=True,
    )

    response = await client.get(
        f"{BASE_URL}/{uuid4()}",
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "WORKER_SUBSCRIPTION_REFUND_NOT_FOUND"
