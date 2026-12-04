"""Registration verification challenge validation and account activation."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.verification_security import verify_verification_code
from app.models.identity import User, VerificationChallenge, VerificationDeliveryOutbox

MAX_VERIFICATION_ATTEMPTS = 5


def verify_registration_challenge(
    db: Session,
    *,
    challenge_id: UUID,
    code: str,
    now: datetime | None = None,
) -> User | None:
    """Verify a registration challenge and activate its account atomically.

    The caller owns the transaction and must commit both successful
    verification and failed-attempt changes.
    """
    current = now or datetime.now(UTC)

    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("The verification timestamp must be timezone-aware.")

    current = current.astimezone(UTC)

    # Use the same lock order as the delivery dispatcher:
    # outbox -> challenge -> user.
    outbox = db.execute(
        select(VerificationDeliveryOutbox)
        .where(VerificationDeliveryOutbox.challenge_id == challenge_id)
        .with_for_update()
    ).scalar_one_or_none()

    if outbox is None:
        return None

    challenge = db.execute(
        select(VerificationChallenge)
        .where(VerificationChallenge.id == challenge_id)
        .with_for_update()
    ).scalar_one_or_none()

    if challenge is None:
        return None

    user = db.execute(
        select(User).where(User.id == challenge.user_id).with_for_update()
    ).scalar_one_or_none()

    if user is None:
        return None

    if (
        challenge.purpose != "registration"
        or challenge.channel not in {"whatsapp", "email"}
        or challenge.expires_at <= current
        or outbox.expires_at <= current
        or challenge.consumed_at is not None
        or challenge.invalidated_at is not None
        or challenge.attempts >= MAX_VERIFICATION_ATTEMPTS
        or outbox.status not in {"processing", "submitted", "uncertain"}
        or user.account_status != "pending_verification"
        or user.phone_verified_at is not None
        or user.email_verified_at is not None
        or user.registration_verification_channel != challenge.channel
    ):
        return None

    expected_destination = user.email if challenge.channel == "email" else user.phone_number

    if expected_destination is None or challenge.destination != expected_destination:
        return None

    valid_code = verify_verification_code(
        secret_key=settings.auth_secret_key.get_secret_value(),
        expected_hash=challenge.code_hash,
        challenge_id=challenge.id,
        user_id=user.id,
        channel=challenge.channel,
        purpose=challenge.purpose,
        destination=challenge.destination,
        code=code,
    )

    if not valid_code:
        challenge.attempts += 1

        if challenge.attempts >= MAX_VERIFICATION_ATTEMPTS:
            challenge.invalidated_at = current

            if outbox.status in {"queued", "processing"}:
                outbox.status = "cancelled"
                outbox.encrypted_payload = None
                outbox.claimed_at = None
                outbox.submitted_at = None
                outbox.last_error = "challenge_attempt_limit"

        db.flush()
        return None

    challenge.consumed_at = current
    user.account_status = "active"

    if challenge.channel == "whatsapp":
        user.phone_verified_at = current
    else:
        user.email_verified_at = current

    if outbox.status in {"queued", "processing"}:
        outbox.status = "cancelled"
        outbox.encrypted_payload = None
        outbox.claimed_at = None
        outbox.submitted_at = None
        outbox.last_error = "challenge_verified"

    db.flush()
    return user
