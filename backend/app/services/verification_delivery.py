"""Durable verification-delivery outbox claim and lifecycle operations."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)


@dataclass(frozen=True)
class VerificationDeliveryClaim:
    """Immutable snapshot of a claimed verification delivery."""

    outbox_id: UUID
    challenge_id: UUID
    user_id: UUID
    claimed_at: datetime
    channel: str
    destination: str = field(repr=False)
    encrypted_payload: str = field(repr=False)


def claim_next_verification_delivery(
    db: Session,
) -> VerificationDeliveryClaim | None:
    """Claim the next valid registration delivery without performing I/O."""
    while True:
        now = datetime.now(UTC)

        row = db.execute(
            select(
                VerificationDeliveryOutbox,
                VerificationChallenge,
                User,
            )
            .join(
                VerificationChallenge,
                VerificationChallenge.id == VerificationDeliveryOutbox.challenge_id,
            )
            .join(User, User.id == VerificationChallenge.user_id)
            .where(
                VerificationDeliveryOutbox.status == "queued",
                VerificationDeliveryOutbox.available_at <= now,
            )
            .order_by(
                VerificationDeliveryOutbox.available_at,
                VerificationDeliveryOutbox.created_at,
            )
            .with_for_update(
                of=VerificationDeliveryOutbox,
                skip_locked=True,
            )
            .limit(1)
        ).first()

        if row is None:
            return None

        outbox, challenge, user = row

        invalid_reason = _invalid_registration_delivery_reason(
            outbox=outbox,
            challenge=challenge,
            user=user,
            now=now,
        )

        if invalid_reason is not None:
            _finish_without_submission(
                outbox,
                status="cancelled",
                reason=invalid_reason,
            )
            db.flush()
            continue

        outbox.status = "processing"
        outbox.attempt_count += 1
        outbox.claimed_at = now
        outbox.last_error = None
        db.flush()

        return VerificationDeliveryClaim(
            outbox_id=outbox.id,
            challenge_id=challenge.id,
            user_id=user.id,
            claimed_at=now,
            channel=challenge.channel,
            destination=challenge.destination,
            encrypted_payload=outbox.encrypted_payload,
        )


def _invalid_registration_delivery_reason(
    *,
    outbox: VerificationDeliveryOutbox,
    challenge: VerificationChallenge,
    user: User,
    now: datetime,
) -> str | None:
    """Return a non-sensitive reason when a queued delivery is no longer valid."""
    if outbox.encrypted_payload is None or outbox.expires_at <= now or challenge.expires_at <= now:
        return "challenge_expired"

    if challenge.consumed_at is not None or challenge.invalidated_at is not None:
        return "challenge_no_longer_valid"

    if user.phone_verified_at is not None or user.email_verified_at is not None:
        return "account_already_verified"

    if (
        challenge.purpose != "registration"
        or challenge.channel not in {"whatsapp", "email"}
        or user.account_status != "pending_verification"
        or user.registration_verification_channel != challenge.channel
    ):
        return "registration_state_mismatch"

    expected_destination = user.email if challenge.channel == "email" else user.phone_number
    if expected_destination is None or challenge.destination != expected_destination:
        return "registration_destination_mismatch"

    return None


def _finish_without_submission(
    outbox: VerificationDeliveryOutbox,
    *,
    status: str,
    reason: str,
) -> None:
    """Move a queued entry to a terminal state and erase its secret payload."""
    outbox.status = status
    outbox.encrypted_payload = None
    outbox.claimed_at = None
    outbox.submitted_at = None
    outbox.last_error = reason


def _lock_current_claim(
    db: Session,
    claim: VerificationDeliveryClaim,
) -> VerificationDeliveryOutbox | None:
    """Lock and validate the exact processing claim before changing its state."""
    outbox = db.execute(
        select(VerificationDeliveryOutbox)
        .where(VerificationDeliveryOutbox.id == claim.outbox_id)
        .with_for_update()
    ).scalar_one_or_none()

    if (
        outbox is None
        or outbox.status != "processing"
        or outbox.claimed_at != claim.claimed_at
        or outbox.challenge_id != claim.challenge_id
        or outbox.encrypted_payload != claim.encrypted_payload
    ):
        return None

    return outbox


def record_verification_delivery_success(
    db: Session,
    claim: VerificationDeliveryClaim,
    *,
    submitted_at: datetime | None = None,
) -> bool:
    """Record confirmed provider acceptance and erase the encrypted payload."""
    outbox = _lock_current_claim(db, claim)
    if outbox is None:
        return False

    outbox.status = "submitted"
    outbox.submitted_at = submitted_at or datetime.now(UTC)
    outbox.encrypted_payload = None
    outbox.claimed_at = None
    outbox.last_error = None
    db.flush()
    return True


def record_verification_delivery_rejection(
    db: Session,
    claim: VerificationDeliveryClaim,
) -> bool:
    """Record a definite provider rejection without retaining the OTP payload."""
    outbox = _lock_current_claim(db, claim)
    if outbox is None:
        return False

    _finish_without_submission(
        outbox,
        status="failed",
        reason="provider_rejected",
    )
    db.flush()
    return True


def record_verification_delivery_uncertain(
    db: Session,
    claim: VerificationDeliveryClaim,
    error: Exception,
) -> bool:
    """Quarantine an ambiguous provider outcome without exposing its message."""
    outbox = _lock_current_claim(db, claim)
    if outbox is None:
        return False

    error_type = type(error).__name__
    safe_error_type = "".join(
        character
        for character in error_type
        if character.isascii() and (character.isalnum() or character == "_")
    )[:80]
    reason = (
        f"provider_outcome_uncertain:{safe_error_type}"
        if safe_error_type
        else "provider_outcome_uncertain"
    )

    _finish_without_submission(
        outbox,
        status="uncertain",
        reason=reason,
    )
    db.flush()
    return True


def mark_expired_verification_delivery_claims_uncertain(
    db: Session,
    *,
    lease_duration: timedelta = timedelta(minutes=5),
    batch_size: int = 100,
) -> int:
    """Quarantine abandoned claims; never automatically queue them for resend."""
    if not isinstance(lease_duration, timedelta) or lease_duration <= timedelta(0):
        raise ValueError("lease_duration must be a positive timedelta.")

    if (
        not isinstance(batch_size, int)
        or isinstance(batch_size, bool)
        or not 1 <= batch_size <= 500
    ):
        raise ValueError("batch_size must be between 1 and 500.")

    cutoff = datetime.now(UTC) - lease_duration

    rows = db.execute(
        select(VerificationDeliveryOutbox)
        .where(
            VerificationDeliveryOutbox.status == "processing",
            VerificationDeliveryOutbox.claimed_at <= cutoff,
        )
        .order_by(VerificationDeliveryOutbox.claimed_at)
        .with_for_update(skip_locked=True)
        .limit(batch_size)
    ).scalars()

    recovered = 0
    for outbox in rows:
        _finish_without_submission(
            outbox,
            status="uncertain",
            reason="claim_lease_expired",
        )
        recovered += 1

    db.flush()
    return recovered


def validate_verification_delivery_claim(
    db: Session,
    claim: VerificationDeliveryClaim,
) -> bool:
    """Revalidate a committed claim immediately before external delivery."""
    outbox = _lock_current_claim(db, claim)
    if outbox is None:
        return False

    row = db.execute(
        select(VerificationChallenge, User)
        .join(User, User.id == VerificationChallenge.user_id)
        .where(VerificationChallenge.id == claim.challenge_id)
        .with_for_update()
    ).first()

    if row is None:
        _finish_without_submission(
            outbox,
            status="cancelled",
            reason="challenge_or_user_missing",
        )
        db.flush()
        return False

    challenge, user = row
    invalid_reason = _invalid_registration_delivery_reason(
        outbox=outbox,
        challenge=challenge,
        user=user,
        now=datetime.now(UTC),
    )

    if (
        invalid_reason is not None
        or challenge.id != claim.challenge_id
        or user.id != claim.user_id
        or challenge.channel != claim.channel
        or challenge.destination != claim.destination
    ):
        _finish_without_submission(
            outbox,
            status="cancelled",
            reason=invalid_reason or "claim_context_mismatch",
        )
        db.flush()
        return False

    return True


def record_verification_delivery_failure(
    db: Session,
    claim: VerificationDeliveryClaim,
    *,
    reason: str,
) -> bool:
    """Record a known pre-delivery failure using a fixed safe reason."""
    allowed_reasons = {
        "invalid_payload",
        "encryption_unavailable",
    }
    if reason not in allowed_reasons:
        raise ValueError("Unsupported verification delivery failure reason.")

    outbox = _lock_current_claim(db, claim)
    if outbox is None:
        return False

    _finish_without_submission(
        outbox,
        status="failed",
        reason=reason,
    )
    db.flush()
    return True
