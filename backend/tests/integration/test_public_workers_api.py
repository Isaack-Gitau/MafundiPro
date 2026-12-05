from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies.database import get_db
from app.core.config import settings
from app.main import app
from app.models.identity import User
from app.models.worker import WorkerProfession, WorkerProfile, WorkerSkill
from app.models.worker_subscription import (
    WorkerSubscription,
    WorkerSubscriptionPayment,
    WorkerSubscriptionPeriod,
)
from app.models.worker_subscription_refund import WorkerSubscriptionRefund
from app.services.taxonomy import (
    associate_skill,
    create_category,
    create_skill,
)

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
    """Provide a session for preparing test data."""
    with test_database() as session:
        yield session


@pytest_asyncio.fixture
async def client(test_database) -> AsyncIterator[AsyncClient]:
    """Provide an HTTP client using the isolated PostgreSQL test database."""
    previous_overrides = app.dependency_overrides.copy()

    def override_get_db() -> Generator[Session]:
        with test_database() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    try:
        transport = ASGITransport(app=app)

        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def grant_worker_subscription(
    db: Session,
    user: User,
    *,
    period_state: str = "valid",
) -> None:
    """Grant a test subscription period with a configurable visibility state."""
    now = datetime.now(UTC)

    if period_state == "valid":
        starts_at = now - timedelta(days=10)
        ends_at = now + timedelta(days=20)
    elif period_state == "expired":
        starts_at = now - timedelta(days=33)
        ends_at = now - timedelta(days=3)
    elif period_state == "grace":
        starts_at = now - timedelta(days=31)
        ends_at = now - timedelta(days=1)
    elif period_state == "future":
        starts_at = now + timedelta(days=1)
        ends_at = now + timedelta(days=31)
    else:
        raise ValueError(f"Unsupported period state: {period_state}")

    subscription = WorkerSubscription(
        user_id=user.id,
        paid_through_at=max(ends_at, now),
    )
    db.add(subscription)
    db.flush()

    payment = WorkerSubscriptionPayment(
        user_id=user.id,
        provider="test",
        provider_environment="sandbox",
        idempotency_key=f"public-worker-test-{uuid4().hex}",
        amount=Decimal("50.00"),
        currency_code="KES",
        subscription_duration_days=30,
        grace_period_days=2,
        status="succeeded",
        payer_phone=user.phone_number,
        verified_at=now,
    )
    db.add(payment)
    db.flush()

    db.add(
        WorkerSubscriptionPeriod(
            subscription_id=subscription.id,
            user_id=user.id,
            payment_id=payment.id,
            starts_at=starts_at,
            ends_at=ends_at,
            grace_period_days=2,
            granted_at=now,
        )
    )
    db.flush()


def create_public_worker(
    db: Session,
    *,
    display_name: str = "Public Test Worker",
    bio: str | None = "Experienced residential maintenance worker.",
    service_description: str | None = "Electrical repairs and installations.",
    experience_years: int | None = 8,
    availability: str = "available",
    account_status: str = "active",
    period_state: str = "valid",
    profession_name: str | None = None,
    skill_names: list[str] | None = None,
    created_at: datetime | None = None,
) -> tuple[User, WorkerProfile, object, list[object]]:
    """Create a worker with optional subscription and taxonomy selections."""
    unique_id = uuid4().hex[:12]

    user = User(
        full_name="Public Worker Test Account",
        username=f"publicworker_{unique_id}",
        username_key=f"publicworker_{unique_id}",
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash="test-password-hash",
        account_status=account_status,
        phone_verified_at=datetime.now(UTC),
    )
    db.add(user)
    db.flush()

    if period_state != "none":
        grant_worker_subscription(
            db,
            user,
            period_state=period_state,
        )

    profile = WorkerProfile(
        user_id=user.id,
        display_name=display_name,
        bio=bio,
        service_description=service_description,
        experience_years=experience_years,
        availability=availability,
        created_at=created_at,
    )
    db.add(profile)
    db.flush()

    category = None
    skills = []

    if profession_name is not None:
        category = create_category(
            db,
            f"{profession_name} {unique_id}",
        )

        profession = WorkerProfession(
            worker_profile_id=profile.id,
            category_id=category.id,
        )
        db.add(profession)
        db.flush()

        for skill_name in skill_names or []:
            skill = create_skill(
                db,
                f"{skill_name} {unique_id}",
            )
            associate_skill(db, category.id, skill.id)

            selected_skill = WorkerSkill(
                worker_profile_id=profile.id,
                main_category_id=category.id,
                category_id=category.id,
                skill_id=skill.id,
            )
            db.add(selected_skill)
            skills.append(skill)

        db.flush()

    return user, profile, category, skills


async def test_list_public_workers_returns_paginated_results(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, first, _, _ = create_public_worker(
        db_session,
        display_name="First Public Worker",
    )
    _, second, _, _ = create_public_worker(
        db_session,
        display_name="Second Public Worker",
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"page": 1, "page_size": 1},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 2
    assert data["page"] == 1
    assert data["page_size"] == 1
    assert data["pages"] == 2
    assert len(data["items"]) == 1
    assert data["items"][0]["id"] in {
        str(first.id),
        str(second.id),
    }


async def test_public_worker_list_excludes_ineligible_accounts(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, eligible, _, _ = create_public_worker(db_session)

    create_public_worker(
        db_session,
        display_name="No Subscription Worker",
        period_state="none",
    )
    create_public_worker(
        db_session,
        display_name="Expired Subscription Worker",
        period_state="expired",
    )
    create_public_worker(
        db_session,
        display_name="Future Subscription Worker",
        period_state="future",
    )
    create_public_worker(
        db_session,
        display_name="Suspended Worker",
        account_status="suspended",
    )

    response = await client.get("/api/v1/public/workers")

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert [item["id"] for item in data["items"]] == [str(eligible.id)]


async def test_public_worker_detail_returns_safe_profile_data(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, category, skills = create_public_worker(
        db_session,
        display_name="Licensed Electrician",
        bio="Experienced electrical technician.",
        service_description="Residential wiring and electrical repairs.",
        experience_years=12,
        availability="available",
        profession_name="Electrical",
        skill_names=["Residential Wiring"],
    )

    response = await client.get(
        f"/api/v1/public/workers/{profile.id}",
    )

    assert response.status_code == 200

    data = response.json()

    assert data["id"] == str(profile.id)
    assert data["display_name"] == "Licensed Electrician"
    assert data["bio"] == "Experienced electrical technician."
    assert data["service_description"] == ("Residential wiring and electrical repairs.")
    assert data["experience_years"] == 12
    assert data["availability"] == "available"

    assert len(data["professions"]) == 1
    assert data["professions"][0]["category_id"] == str(category.id)
    assert data["professions"][0]["category_name"] == category.name
    assert data["professions"][0]["skills"][0]["skill_id"] == str(skills[0].id)

    forbidden_fields = {
        "user_id",
        "phone_number",
        "email",
        "account_status",
        "password_hash",
        "phone_verified_at",
        "email_verified_at",
    }

    assert forbidden_fields.isdisjoint(data)


async def test_public_worker_remains_visible_during_subscription_grace_period(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, _ = create_public_worker(
        db_session,
        period_state="grace",
    )

    list_response = await client.get(
        "/api/v1/public/workers",
    )
    detail_response = await client.get(
        f"/api/v1/public/workers/{profile.id}",
    )

    assert list_response.status_code == 200
    assert any(item["id"] == str(profile.id) for item in list_response.json()["items"])
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == str(profile.id)


async def test_public_worker_detail_hides_expired_subscription(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, _ = create_public_worker(
        db_session,
        period_state="expired",
    )

    response = await client.get(
        f"/api/v1/public/workers/{profile.id}",
    )

    assert response.status_code == 404


async def test_public_worker_detail_hides_worker_without_subscription(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, _ = create_public_worker(
        db_session,
        period_state="none",
    )

    response = await client.get(
        f"/api/v1/public/workers/{profile.id}",
    )

    assert response.status_code == 404


async def test_public_worker_detail_returns_404_for_unknown_profile(
    client: AsyncClient,
) -> None:
    response = await client.get(
        f"/api/v1/public/workers/{uuid4()}",
    )

    assert response.status_code == 404


async def test_public_worker_search_matches_profile_text(
    client: AsyncClient,
    db_session: Session,
) -> None:
    matching, profile, _, _ = create_public_worker(
        db_session,
        display_name="Specialist Technician",
        bio="Experienced solar installation professional.",
    )
    create_public_worker(
        db_session,
        display_name="General Carpenter",
        bio="Furniture construction and repairs.",
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"keyword": "solar installation"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)
    assert matching.id is not None


async def test_public_worker_search_matches_profession_name(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, _ = create_public_worker(
        db_session,
        profession_name="Electrical",
    )
    create_public_worker(
        db_session,
        profession_name="Plumbing",
        bio="Water system maintenance specialist.",
        service_description="Pipe repairs and plumbing installations.",
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"keyword": "Electrical"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)


async def test_public_worker_search_matches_skill_name(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, _ = create_public_worker(
        db_session,
        profession_name="Electrical",
        skill_names=["Solar Panel Installation"],
    )
    create_public_worker(
        db_session,
        profession_name="Plumbing",
        skill_names=["Pipe Repairs"],
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"keyword": "Solar Panel Installation"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)


async def test_public_worker_search_supports_profession_filter(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, category, _ = create_public_worker(
        db_session,
        profession_name="Electrical",
    )
    create_public_worker(
        db_session,
        profession_name="Plumbing",
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"profession_category_id": str(category.id)},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)


async def test_public_worker_search_supports_skill_filter(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, skills = create_public_worker(
        db_session,
        profession_name="Electrical",
        skill_names=["Wiring"],
    )
    create_public_worker(
        db_session,
        profession_name="Plumbing",
        skill_names=["Pipe Repairs"],
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"skill_ids": str(skills[0].id)},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)


async def test_public_worker_search_supports_availability_filter(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, available, _, _ = create_public_worker(
        db_session,
        availability="available",
    )
    create_public_worker(
        db_session,
        availability="busy",
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"availability": "available"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(available.id)


async def test_public_worker_list_hides_inactive_profession_category(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, category, _ = create_public_worker(
        db_session,
        profession_name="Electrical",
    )
    category.is_active = False
    db_session.flush()

    response = await client.get(
        "/api/v1/public/workers",
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)
    assert data["items"][0]["professions"] == []


async def test_public_worker_filters_reject_active_skills_under_inactive_professions(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, category, skills = create_public_worker(
        db_session,
        profession_name="Electrical",
        skill_names=["Wiring"],
    )
    category.is_active = False
    db_session.flush()

    skill_response = await client.get(
        "/api/v1/public/workers",
        params={"skill_ids": str(skills[0].id)},
    )
    keyword_response = await client.get(
        "/api/v1/public/workers",
        params={"keyword": "Wiring"},
    )

    assert skill_response.status_code == 200
    assert skill_response.json()["total"] == 0

    assert keyword_response.status_code == 200
    assert keyword_response.json()["total"] == 0

    assert profile.id is not None


async def test_public_worker_list_hides_inactive_selected_skill(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, _, skills = create_public_worker(
        db_session,
        profession_name="Electrical",
        skill_names=["Wiring"],
    )
    skills[0].is_active = False
    db_session.flush()

    response = await client.get(
        "/api/v1/public/workers",
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert data["items"][0]["id"] == str(profile.id)
    assert data["items"][0]["professions"][0]["skills"] == []


async def test_public_worker_filters_do_not_match_inactive_taxonomy(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile, category, skills = create_public_worker(
        db_session,
        profession_name="Electrical",
        skill_names=["Wiring"],
    )
    category.is_active = False
    skills[0].is_active = False
    db_session.flush()

    profession_response = await client.get(
        "/api/v1/public/workers",
        params={"profession_category_id": str(category.id)},
    )
    skill_response = await client.get(
        "/api/v1/public/workers",
        params={"skill_ids": str(skills[0].id)},
    )
    keyword_response = await client.get(
        "/api/v1/public/workers",
        params={"keyword": "Wiring"},
    )

    assert profession_response.status_code == 200
    assert profession_response.json()["total"] == 0

    assert skill_response.status_code == 200
    assert skill_response.json()["total"] == 0

    assert keyword_response.status_code == 200
    assert keyword_response.json()["total"] == 0

    assert profile.id is not None


async def test_public_worker_relevance_sorting_ranks_profile_text_before_taxonomy(
    client: AsyncClient,
    db_session: Session,
) -> None:
    _, profile_text_match, _, _ = create_public_worker(
        db_session,
        display_name="Solar Specialist",
    )
    _, profession_match, _, _ = create_public_worker(
        db_session,
        display_name="Profession Match",
        profession_name="Solar Installation",
    )
    _, skill_match, _, _ = create_public_worker(
        db_session,
        display_name="Skill Match",
        profession_name="Electrical Work",
        skill_names=["Solar Wiring"],
    )

    response = await client.get(
        "/api/v1/public/workers",
        params={"keyword": "Solar", "sort": "relevance"},
    )

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [
        str(profile_text_match.id),
        str(profession_match.id),
        str(skill_match.id),
    ]


async def test_public_worker_sorting_supports_oldest_and_newest(
    client: AsyncClient,
    db_session: Session,
) -> None:
    now = datetime.now(UTC)

    _, older, _, _ = create_public_worker(
        db_session,
        display_name="Older Worker",
        created_at=now - timedelta(days=2),
    )
    _, newer, _, _ = create_public_worker(
        db_session,
        display_name="Newer Worker",
        created_at=now - timedelta(days=1),
    )

    newest_response = await client.get(
        "/api/v1/public/workers",
        params={"sort": "newest"},
    )
    oldest_response = await client.get(
        "/api/v1/public/workers",
        params={"sort": "oldest"},
    )

    assert newest_response.status_code == 200
    assert oldest_response.status_code == 200

    newest_items = newest_response.json()["items"]
    oldest_items = oldest_response.json()["items"]

    assert newest_items[0]["id"] == str(newer.id)
    assert oldest_items[0]["id"] == str(older.id)


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page_size": 0},
        {"page_size": 101},
        {"availability": "invalid"},
        {"sort": "invalid"},
        {"keyword": ""},
        {"profession_category_id": "not-a-uuid"},
        {"skill_ids": "not-a-uuid"},
        {"skill_ids": [str(uuid4()) for _ in range(21)]},
    ],
)
async def test_invalid_public_worker_query_parameters_return_422(
    client: AsyncClient,
    params: dict,
) -> None:
    response = await client.get(
        "/api/v1/public/workers",
        params=params,
    )

    assert response.status_code == 422


async def test_relevance_sorting_without_keyword_returns_422(
    client: AsyncClient,
) -> None:
    response = await client.get(
        "/api/v1/public/workers",
        params={"sort": "relevance"},
    )

    assert response.status_code == 422


async def test_invalid_public_worker_uuid_returns_422(
    client: AsyncClient,
) -> None:
    response = await client.get(
        "/api/v1/public/workers/not-a-uuid",
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("refund_status", "refund_details", "expected_visibility"),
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
async def test_public_worker_visibility_respects_refund_status(
    client: AsyncClient,
    db_session: Session,
    refund_status: str,
    refund_details: dict,
    expected_visibility: bool,
) -> None:
    user, profile, _, _ = create_public_worker(db_session)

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
            reason="Public worker refund visibility regression test.",
            status=refund_status,
            initiated_by_user_id=user.id,
            **resolved_details,
        )
    )
    db_session.flush()

    list_response = await client.get("/api/v1/public/workers")
    detail_response = await client.get(f"/api/v1/public/workers/{profile.id}")

    assert list_response.status_code == 200

    listed = any(item["id"] == str(profile.id) for item in list_response.json()["items"])
    assert listed is expected_visibility

    if expected_visibility:
        assert detail_response.status_code == 200
        assert detail_response.json()["id"] == str(profile.id)
    else:
        assert detail_response.status_code == 404
