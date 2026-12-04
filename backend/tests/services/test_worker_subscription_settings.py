from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.session import engine
from app.models.identity import User, UserRole
from app.models.worker_subscription import (
    WorkerSubscriptionSettingChange,
    WorkerSubscriptionSettings,
)
from app.services.worker_subscription_settings import (
    WorkerSubscriptionSettingsValidationError,
    update_worker_subscription_settings,
)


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


def create_test_user(
    db: Session,
    *,
    roles: tuple[str, ...] = (),
) -> User:
    unique_id = uuid4().hex[:12]
    user = User(
        full_name="Worker Settings Test User",
        username=f"worker_settings_{unique_id}",
        username_key=f"worker_settings_{unique_id}",
        phone_number=f"+2547{uuid4().int % 100_000_000:08d}",
        password_hash="test-password-hash",
        account_status="active",
        phone_verified_at=datetime.now(UTC),
    )
    user.roles.extend(UserRole(role=role) for role in roles)

    db.add(user)
    db.flush()
    return user


def history(db: Session) -> list[WorkerSubscriptionSettingChange]:
    return (
        db.query(WorkerSubscriptionSettingChange)
        .order_by(WorkerSubscriptionSettingChange.setting_name)
        .all()
    )


def test_admin_change_updates_settings_and_records_history(
    db_session: Session,
) -> None:
    admin = create_test_user(db_session, roles=("admin",))

    changes = update_worker_subscription_settings(
        db_session,
        source="admin",
        changed_by_user_id=admin.id,
        subscription_price=Decimal("75.50"),
        subscription_duration_days=45,
        grace_period_days=5,
    )

    settings = db_session.get(WorkerSubscriptionSettings, 1)

    assert settings is not None
    assert settings.subscription_price == Decimal("75.50")
    assert settings.subscription_duration_days == 45
    assert settings.grace_period_days == 5
    assert settings.updated_by_user_id == admin.id
    assert len(changes) == 3

    rows = history(db_session)
    assert [row.setting_name for row in rows] == [
        "grace_period_days",
        "subscription_duration_days",
        "subscription_price",
    ]
    assert all(row.source == "admin" for row in rows)
    assert all(row.changed_by_user_id == admin.id for row in rows)


def test_cli_change_updates_settings_and_records_history(
    db_session: Session,
) -> None:
    changes = update_worker_subscription_settings(
        db_session,
        source="cli",
        subscription_price=60,
    )

    settings = db_session.get(WorkerSubscriptionSettings, 1)

    assert settings is not None
    assert settings.subscription_price == Decimal("60")
    assert settings.updated_by_user_id is None
    assert len(changes) == 1

    row = history(db_session)[0]
    assert row.setting_name == "subscription_price"
    assert row.old_value == Decimal("50.00")
    assert row.new_value == Decimal("60")
    assert row.source == "cli"
    assert row.changed_by_user_id is None


def test_admin_change_requires_actor(db_session: Session) -> None:
    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None
    before = settings.subscription_price

    with pytest.raises(
        WorkerSubscriptionSettingsValidationError,
        match="actor is required",
    ):
        update_worker_subscription_settings(
            db_session,
            source="admin",
            subscription_price=75,
        )

    assert settings.subscription_price == before
    assert history(db_session) == []


def test_database_rejects_admin_history_without_actor(
    db_session: Session,
) -> None:
    change = WorkerSubscriptionSettingChange(
        setting_name="subscription_price",
        old_value=Decimal("50"),
        new_value=Decimal("75"),
        changed_by_user_id=None,
        source="admin",
    )

    savepoint = db_session.begin_nested()
    db_session.add(change)

    with pytest.raises(IntegrityError):
        db_session.flush()

    savepoint.rollback()
    assert history(db_session) == []


def test_admin_change_rejects_nonexistent_actor(db_session: Session) -> None:
    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None
    before = settings.subscription_price

    with pytest.raises(
        WorkerSubscriptionSettingsValidationError,
        match="does not have",
    ):
        update_worker_subscription_settings(
            db_session,
            source="admin",
            changed_by_user_id=uuid4(),
            subscription_price=75,
        )

    assert settings.subscription_price == before
    assert history(db_session) == []


@pytest.mark.parametrize("roles", [(), ("moderator",)])
def test_admin_change_rejects_non_admin_actor(
    db_session: Session,
    roles: tuple[str, ...],
) -> None:
    user = create_test_user(db_session, roles=roles)
    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None
    before = settings.subscription_price

    with pytest.raises(
        WorkerSubscriptionSettingsValidationError,
        match="does not have",
    ):
        update_worker_subscription_settings(
            db_session,
            source="admin",
            changed_by_user_id=user.id,
            subscription_price=75,
        )

    assert settings.subscription_price == before
    assert history(db_session) == []


def test_unchanged_values_write_nothing(db_session: Session) -> None:
    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None

    changes = update_worker_subscription_settings(
        db_session,
        source="cli",
        subscription_price=settings.subscription_price,
        subscription_duration_days=settings.subscription_duration_days,
        grace_period_days=settings.grace_period_days,
    )

    assert changes == []
    assert history(db_session) == []


@pytest.mark.parametrize(
    "price",
    [
        Decimal("1.00"),
        Decimal("100000.00"),
        Decimal("50.25"),
        1,
        100000,
    ],
)
def test_valid_subscription_prices_are_accepted(
    db_session: Session,
    price: Decimal | int,
) -> None:
    changes = update_worker_subscription_settings(
        db_session,
        source="cli",
        subscription_price=price,
    )

    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None
    assert settings.subscription_price == Decimal(str(price))
    assert len(changes) == 1


@pytest.mark.parametrize(
    "price",
    [
        0,
        -1,
        100001,
        True,
        False,
        5.5,
        "50",
        Decimal("1.001"),
        Decimal("100000.001"),
        Decimal("NaN"),
        Decimal("Infinity"),
    ],
)
def test_invalid_subscription_prices_are_rejected(
    db_session: Session,
    price: object,
) -> None:
    with pytest.raises(WorkerSubscriptionSettingsValidationError):
        update_worker_subscription_settings(
            db_session,
            source="cli",
            subscription_price=price,
        )

    assert history(db_session) == []


@pytest.mark.parametrize(
    ("field", "valid_values"),
    [
        ("subscription_duration_days", (1, 365)),
        ("grace_period_days", (0, 30)),
    ],
)
def test_integer_setting_boundaries_are_accepted(
    db_session: Session,
    field: str,
    valid_values: tuple[int, int],
) -> None:
    for value in valid_values:
        changes = update_worker_subscription_settings(
            db_session,
            source="cli",
            **{field: value},
        )
        assert len(changes) == 1


@pytest.mark.parametrize(
    ("field", "invalid_values"),
    [
        ("subscription_duration_days", (0, -1, 366, True, 30.5)),
        ("grace_period_days", (-1, 31, True, 2.5)),
    ],
)
def test_invalid_integer_settings_are_rejected(
    db_session: Session,
    field: str,
    invalid_values: tuple[object, ...],
) -> None:
    for value in invalid_values:
        with pytest.raises(WorkerSubscriptionSettingsValidationError):
            update_worker_subscription_settings(
                db_session,
                source="cli",
                **{field: value},
            )

        assert history(db_session) == []


def test_unknown_change_source_is_rejected(db_session: Session) -> None:
    with pytest.raises(
        WorkerSubscriptionSettingsValidationError,
        match="Unknown change source",
    ):
        update_worker_subscription_settings(
            db_session,
            source="unknown",
            subscription_price=75,
        )

    assert history(db_session) == []


def test_one_invalid_value_rejects_the_whole_change(
    db_session: Session,
) -> None:
    settings = db_session.get(WorkerSubscriptionSettings, 1)
    assert settings is not None

    before = (
        settings.subscription_price,
        settings.subscription_duration_days,
        settings.grace_period_days,
    )

    with pytest.raises(WorkerSubscriptionSettingsValidationError):
        update_worker_subscription_settings(
            db_session,
            source="cli",
            subscription_price=60,
            subscription_duration_days=45,
            grace_period_days=31,
        )

    assert (
        settings.subscription_price,
        settings.subscription_duration_days,
        settings.grace_period_days,
    ) == before
    assert history(db_session) == []
