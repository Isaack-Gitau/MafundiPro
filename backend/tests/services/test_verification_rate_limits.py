from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_login_rate_limit_key
from app.models.login_rate_limit import LoginRateLimit
from app.services.verification_rate_limits import (
    VerificationRateLimitExceeded,
    check_verification_rate_limit,
    record_failed_verification,
)


@pytest.fixture(scope="session")
def test_engine():
    """Connect exclusively to the isolated PostgreSQL test database."""
    from sqlalchemy import create_engine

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
    """Provide a rollback-isolated database session."""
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
            if transaction.is_active:
                transaction.rollback()


def test_challenge_ip_limit_blocks_after_five_failures(
    db_session: Session,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    challenge_id = uuid4()
    client_ip = "192.0.2.80"

    for _ in range(5):
        record_failed_verification(
            db_session,
            challenge_id,
            client_ip,
            now=now,
        )

    with pytest.raises(VerificationRateLimitExceeded) as exc_info:
        check_verification_rate_limit(
            db_session,
            challenge_id,
            client_ip,
            now=now,
        )

    assert exc_info.value.retry_after_seconds == 900


def test_verification_ip_limit_blocks_across_challenges(
    db_session: Session,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    client_ip = "192.0.2.81"

    for _ in range(30):
        record_failed_verification(
            db_session,
            uuid4(),
            client_ip,
            now=now,
        )

    with pytest.raises(VerificationRateLimitExceeded):
        check_verification_rate_limit(
            db_session,
            uuid4(),
            client_ip,
            now=now,
        )


def test_verification_rate_limit_window_expires(
    db_session: Session,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    challenge_id = uuid4()
    client_ip = "192.0.2.82"

    for _ in range(5):
        record_failed_verification(
            db_session,
            challenge_id,
            client_ip,
            now=now,
        )

    after_window = now + timedelta(minutes=15)

    check_verification_rate_limit(
        db_session,
        challenge_id,
        client_ip,
        now=after_window,
    )

    record_failed_verification(
        db_session,
        challenge_id,
        client_ip,
        now=after_window,
    )

    key_hash = hash_login_rate_limit_key(
        settings.auth_secret_key.get_secret_value(),
        "challenge_ip",
        f"{challenge_id}:{ip_address(client_ip).compressed}",
    )

    row = db_session.scalar(
        select(LoginRateLimit).where(
            LoginRateLimit.scope == "challenge_ip",
            LoginRateLimit.key_hash == key_hash,
        )
    )

    assert row is not None
    assert row.attempts == 1
    assert row.window_started_at == after_window
    assert row.blocked_until is None


@pytest.mark.parametrize(
    "client_ip",
    [
        "",
        "not-an-ip",
    ],
)
def test_verification_rate_limit_rejects_invalid_ip(
    db_session: Session,
    client_ip: str,
) -> None:
    with pytest.raises(ValueError):
        record_failed_verification(
            db_session,
            uuid4(),
            client_ip,
        )


def test_verification_rate_limit_rejects_naive_timestamp(
    db_session: Session,
) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        check_verification_rate_limit(
            db_session,
            uuid4(),
            "192.0.2.83",
            now=datetime(2026, 12, 1, 12, 0),
        )
