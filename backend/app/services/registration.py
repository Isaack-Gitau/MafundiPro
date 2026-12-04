import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.core.verification_security import (
    encrypt_verification_payload,
    generate_verification_code,
    hash_verification_code,
)
from app.models.identity import (
    User,
    VerificationChallenge,
    VerificationDeliveryOutbox,
)
from app.schemas.auth import RegistrationCreate

VERIFICATION_CHALLENGE_LIFETIME = timedelta(minutes=10)


class RegistrationError(Exception):
    """Base exception for registration errors."""


class RegistrationConflictError(RegistrationError):
    """Raised when registration details conflict with an existing account."""


class RegistrationConfigurationError(RegistrationError):
    """Raised when secure registration verification is not configured."""


def register_user(
    db: Session,
    registration: RegistrationCreate,
) -> User:
    """Create a pending account and its encrypted verification delivery work."""
    encryption_setting = settings.verification_delivery_encryption_key

    if encryption_setting is None:
        raise RegistrationConfigurationError(
            "Registration verification delivery is not configured."
        )

    encryption_key = encryption_setting.get_secret_value()
    hmac_secret = settings.auth_secret_key.get_secret_value()

    username_key = registration.username.casefold()

    conflict_conditions = [
        User.username_key == username_key,
        User.phone_number == registration.phone_number,
    ]

    if registration.email is not None:
        conflict_conditions.append(func.lower(User.email) == registration.email.casefold())

    existing_user = db.scalar(select(User.id).where(or_(*conflict_conditions)))

    if existing_user is not None:
        raise RegistrationConflictError("An account with these details already exists.")

    user = User(
        full_name=registration.full_name,
        username=registration.username,
        username_key=username_key,
        phone_number=registration.phone_number,
        email=registration.email,
        registration_verification_channel=registration.verification_channel,
        password_hash=hash_password(registration.password),
        account_status="pending_verification",
    )

    now = datetime.now(UTC)
    expires_at = now + VERIFICATION_CHALLENGE_LIFETIME
    channel = registration.verification_channel

    if channel == "email":
        destination = registration.email
    else:
        destination = registration.phone_number

    if destination is None:
        raise RegistrationConfigurationError(
            "Registration verification destination is unavailable."
        )

    code = generate_verification_code()
    challenge_id = uuid4()

    try:
        with db.begin_nested():
            db.add(user)
            db.flush()

            challenge = VerificationChallenge(
                id=challenge_id,
                user_id=user.id,
                channel=channel,
                destination=destination,
                code_hash=hash_verification_code(
                    secret_key=hmac_secret,
                    challenge_id=challenge_id,
                    user_id=user.id,
                    channel=channel,
                    purpose="registration",
                    destination=destination,
                    code=code,
                ),
                purpose="registration",
                expires_at=expires_at,
                attempts=0,
            )
            db.add(challenge)
            db.flush()

            payload = json.dumps(
                {
                    "challenge_id": str(challenge.id),
                    "user_id": str(user.id),
                    "channel": channel,
                    "destination": destination,
                    "code": code,
                },
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("utf-8")

            encrypted_payload = encrypt_verification_payload(
                encryption_key=encryption_key,
                payload=payload,
            )

            outbox_entry = VerificationDeliveryOutbox(
                challenge_id=challenge.id,
                encrypted_payload=encrypted_payload,
                status="queued",
                attempt_count=0,
                available_at=now,
                expires_at=expires_at,
            )
            db.add(outbox_entry)
            db.flush()

    except IntegrityError as exc:
        diagnostic = getattr(exc.orig, "diag", None)
        constraint_name = getattr(diagnostic, "constraint_name", None)

        if constraint_name in {
            "uq_users_username_key",
            "uq_users_phone_number",
            "uq_users_email",
        }:
            raise RegistrationConflictError(
                "An account with these details already exists."
            ) from exc

        raise

    return user
