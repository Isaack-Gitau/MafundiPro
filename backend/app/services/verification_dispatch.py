"""Dispatch encrypted registration verification messages."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy.orm import Session

from app.core.verification_security import decrypt_verification_payload
from app.services.verification_delivery import (
    VerificationDeliveryClaim,
    claim_next_verification_delivery,
    record_verification_delivery_failure,
    record_verification_delivery_rejection,
    record_verification_delivery_success,
    record_verification_delivery_uncertain,
    validate_verification_delivery_claim,
)
from app.services.verification_delivery_providers import (
    VerificationDeliveryAccepted,
    VerificationDeliveryProvider,
    VerificationDeliveryRejected,
)

DispatchOutcome = Literal[
    "provider_unavailable",
    "empty",
    "cancelled",
    "failed",
    "submitted",
    "uncertain",
]


def _decode_delivery_payload(
    *,
    encryption_key: str,
    claim: VerificationDeliveryClaim,
) -> str:
    """Decrypt and validate the payload against its committed claim."""
    plaintext = decrypt_verification_payload(
        encryption_key=encryption_key,
        encrypted_payload=claim.encrypted_payload,
    )

    try:
        payload = json.loads(plaintext)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid verification delivery payload.") from exc

    expected_keys = {
        "challenge_id",
        "user_id",
        "channel",
        "destination",
        "code",
    }

    if not isinstance(payload, dict) or set(payload) != expected_keys:
        raise ValueError("Invalid verification delivery payload.")

    if (
        payload["challenge_id"] != str(claim.challenge_id)
        or payload["user_id"] != str(claim.user_id)
        or payload["channel"] != claim.channel
        or payload["destination"] != claim.destination
        or not isinstance(payload["code"], str)
        or re.fullmatch(r"[0-9]{6}", payload["code"]) is None
    ):
        raise ValueError("Verification delivery payload context mismatch.")

    return payload["code"]


def _record_failure(
    session_factory: Callable[[], Session],
    claim: VerificationDeliveryClaim,
    *,
    reason: str,
) -> bool:
    with session_factory() as db:
        recorded = record_verification_delivery_failure(
            db,
            claim,
            reason=reason,
        )
        db.commit()
        return recorded


def _record_rejection(
    session_factory: Callable[[], Session],
    claim: VerificationDeliveryClaim,
) -> bool:
    with session_factory() as db:
        recorded = record_verification_delivery_rejection(db, claim)
        db.commit()
        return recorded


def _record_uncertain(
    session_factory: Callable[[], Session],
    claim: VerificationDeliveryClaim,
    error: Exception,
) -> bool:
    with session_factory() as db:
        recorded = record_verification_delivery_uncertain(
            db,
            claim,
            error,
        )
        db.commit()
        return recorded


def _record_success(
    session_factory: Callable[[], Session],
    claim: VerificationDeliveryClaim,
) -> bool:
    with session_factory() as db:
        recorded = record_verification_delivery_success(
            db,
            claim,
            submitted_at=datetime.now(UTC),
        )
        db.commit()
        return recorded


def dispatch_one_verification_delivery(
    *,
    session_factory: Callable[[], Session],
    provider: VerificationDeliveryProvider | None,
    encryption_key: str | None,
) -> DispatchOutcome:
    """Claim, validate, decrypt, and submit one verification delivery."""
    if provider is None or not encryption_key:
        return "provider_unavailable"

    # Claim in a short transaction. The claim is durable before any I/O.
    with session_factory() as db:
        claim = claim_next_verification_delivery(db)
        db.commit()

    if claim is None:
        return "empty"

    # Revalidate after the claim commit, before decrypting or contacting a provider.
    with session_factory() as db:
        valid = validate_verification_delivery_claim(db, claim)
        db.commit()

    if not valid:
        return "cancelled"

    try:
        code = _decode_delivery_payload(
            encryption_key=encryption_key,
            claim=claim,
        )
    except ValueError:
        if not _record_failure(
            session_factory,
            claim,
            reason="invalid_payload",
        ):
            return "uncertain"
        return "failed"

    try:
        if claim.channel == "whatsapp":
            result = provider.send_whatsapp(
                destination=claim.destination,
                code=code,
            )
        elif claim.channel == "email":
            result = provider.send_email(
                destination=claim.destination,
                code=code,
            )
        else:
            if not _record_failure(
                session_factory,
                claim,
                reason="invalid_payload",
            ):
                return "uncertain"
            return "failed"
    except VerificationDeliveryRejected:
        if not _record_rejection(session_factory, claim):
            return "uncertain"
        return "failed"
    except Exception as exc:
        _record_uncertain(session_factory, claim, exc)
        return "uncertain"

    if not isinstance(result, VerificationDeliveryAccepted):
        _record_uncertain(
            session_factory,
            claim,
            RuntimeError("Unexpected provider response type."),
        )
        return "uncertain"

    if not _record_success(session_factory, claim):
        # The provider accepted the message, but the claim could not be
        # confirmed in the database. Never attempt another delivery.
        return "uncertain"

    return "submitted"
