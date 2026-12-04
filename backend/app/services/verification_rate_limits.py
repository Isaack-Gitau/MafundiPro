from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from math import ceil
from uuid import UUID

from sqlalchemy import and_, case, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_login_rate_limit_key
from app.models.login_rate_limit import LoginRateLimit


class VerificationRateLimitExceeded(Exception):
    """Raised when verification attempts exceed an allowed rate."""

    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Verification attempts are temporarily rate limited.")


def _current_time(now: datetime | None = None) -> datetime:
    """Return a timezone-aware UTC timestamp."""
    current = now or datetime.now(UTC)

    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("The timestamp must be timezone-aware.")

    return current.astimezone(UTC)


def _verification_rate_limit_keys(
    challenge_id: UUID,
    client_ip: str,
) -> tuple[str, str]:
    """Build separate HMAC identifiers for an IP and a challenge/IP pair."""
    if not isinstance(challenge_id, UUID):
        raise ValueError("Challenge ID must be a UUID.")

    if not isinstance(client_ip, str) or not client_ip.strip():
        raise ValueError("Client IP address must be non-empty.")

    normalized_ip = ip_address(client_ip.strip()).compressed
    secret = settings.auth_secret_key.get_secret_value()

    verification_ip_key = hash_login_rate_limit_key(
        secret,
        "verification_ip",
        normalized_ip,
    )

    challenge_ip_key = hash_login_rate_limit_key(
        secret,
        "challenge_ip",
        f"{challenge_id}:{normalized_ip}",
    )

    return verification_ip_key, challenge_ip_key


def check_verification_rate_limit(
    db: Session,
    challenge_id: UUID,
    client_ip: str,
    now: datetime | None = None,
) -> None:
    """Reject attempts when either verification rate-limit scope is blocked."""
    current = _current_time(now)
    verification_ip_key, challenge_ip_key = _verification_rate_limit_keys(
        challenge_id,
        client_ip,
    )

    statement = select(LoginRateLimit.blocked_until).where(
        or_(
            and_(
                LoginRateLimit.scope == "verification_ip",
                LoginRateLimit.key_hash == verification_ip_key,
            ),
            and_(
                LoginRateLimit.scope == "challenge_ip",
                LoginRateLimit.key_hash == challenge_ip_key,
            ),
        )
    )

    blocked_until_values = db.scalars(statement).all()

    active_blocks = [
        blocked_until
        for blocked_until in blocked_until_values
        if blocked_until is not None and blocked_until > current
    ]

    if active_blocks:
        retry_after = max(
            ceil((blocked_until - current).total_seconds()) for blocked_until in active_blocks
        )
        raise VerificationRateLimitExceeded(max(1, retry_after))


def _record_attempt(
    db: Session,
    *,
    scope: str,
    key_hash: str,
    limit: int,
    now: datetime,
    window: timedelta,
) -> None:
    """Atomically increment or reset one PostgreSQL rate-limit counter."""
    table = LoginRateLimit.__table__
    cutoff = now - window

    expired_window = table.c.window_started_at <= cutoff

    next_attempts = case(
        (expired_window, 1),
        else_=table.c.attempts + 1,
    )

    next_window_started_at = case(
        (expired_window, now),
        else_=table.c.window_started_at,
    )

    next_blocked_until = case(
        (expired_window, None),
        (
            table.c.attempts + 1 >= limit,
            table.c.window_started_at + window,
        ),
        else_=table.c.blocked_until,
    )

    statement = insert(LoginRateLimit).values(
        scope=scope,
        key_hash=key_hash,
        window_started_at=now,
        attempts=1,
        blocked_until=None,
        updated_at=now,
    )

    statement = statement.on_conflict_do_update(
        index_elements=[
            table.c.scope,
            table.c.key_hash,
        ],
        set_={
            "attempts": next_attempts,
            "window_started_at": next_window_started_at,
            "blocked_until": next_blocked_until,
            "updated_at": now,
        },
    )

    db.execute(statement)


def record_failed_verification(
    db: Session,
    challenge_id: UUID,
    client_ip: str,
    now: datetime | None = None,
) -> None:
    """Record a failed verification against both configured scopes."""
    current = _current_time(now)
    verification_ip_key, challenge_ip_key = _verification_rate_limit_keys(
        challenge_id,
        client_ip,
    )

    window = timedelta(minutes=settings.verification_rate_limit_window_minutes)

    # Keep a consistent lock acquisition order for concurrent requests.
    _record_attempt(
        db,
        scope="verification_ip",
        key_hash=verification_ip_key,
        limit=settings.verification_rate_limit_ip_attempts,
        now=current,
        window=window,
    )

    _record_attempt(
        db,
        scope="challenge_ip",
        key_hash=challenge_ip_key,
        limit=settings.verification_rate_limit_challenge_ip_attempts,
        now=current,
        window=window,
    )
