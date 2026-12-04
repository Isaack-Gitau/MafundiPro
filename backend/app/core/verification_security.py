"""Security helpers for registration verification codes and delivery payloads."""

import hashlib
import hmac
import json
import re
import secrets
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken

_CODE_PATTERN = re.compile(r"^[0-9]{6}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_CODE_KEY_CONTEXT = b"mafundipro:verification-code:hmac:v1"


def generate_verification_code() -> str:
    """Generate a cryptographically secure six-digit verification code."""
    return f"{secrets.randbelow(1_000_000):06d}"


def _verification_code_key(secret_key: str) -> bytes:
    """Derive a purpose-specific HMAC key from the application secret."""
    if not isinstance(secret_key, str) or not secret_key:
        raise ValueError("A non-empty verification HMAC secret is required.")

    return hmac.new(
        secret_key.encode("utf-8"),
        _CODE_KEY_CONTEXT,
        hashlib.sha256,
    ).digest()


def _verification_code_message(
    *,
    challenge_id: UUID,
    user_id: UUID,
    channel: str,
    purpose: str,
    destination: str,
    code: str,
) -> bytes:
    """Build an unambiguous, challenge-bound verification message."""
    if not isinstance(challenge_id, UUID) or not isinstance(user_id, UUID):
        raise ValueError("Valid challenge and user identifiers are required.")

    for name, value in (
        ("channel", channel),
        ("purpose", purpose),
        ("destination", destination),
    ):
        if not isinstance(value, str) or not value:
            raise ValueError(f"A non-empty {name} is required.")

    if not isinstance(code, str) or not _CODE_PATTERN.fullmatch(code):
        raise ValueError("Verification code must contain exactly six digits.")

    return json.dumps(
        [
            str(challenge_id),
            str(user_id),
            channel,
            purpose,
            destination,
            code,
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")


def hash_verification_code(
    *,
    secret_key: str,
    challenge_id: UUID,
    user_id: UUID,
    channel: str,
    purpose: str,
    destination: str,
    code: str,
) -> str:
    """Return a context-bound HMAC-SHA256 digest for a verification code."""
    key = _verification_code_key(secret_key)
    message = _verification_code_message(
        challenge_id=challenge_id,
        user_id=user_id,
        channel=channel,
        purpose=purpose,
        destination=destination,
        code=code,
    )

    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_verification_code(
    *,
    secret_key: str,
    expected_hash: str,
    challenge_id: UUID,
    user_id: UUID,
    channel: str,
    purpose: str,
    destination: str,
    code: str,
) -> bool:
    """Verify a code using constant-time digest comparison."""
    if not isinstance(expected_hash, str) or not _DIGEST_PATTERN.fullmatch(expected_hash):
        return False

    try:
        actual_hash = hash_verification_code(
            secret_key=secret_key,
            challenge_id=challenge_id,
            user_id=user_id,
            channel=channel,
            purpose=purpose,
            destination=destination,
            code=code,
        )
    except (TypeError, ValueError, UnicodeError):
        return False

    return hmac.compare_digest(actual_hash, expected_hash)


def encrypt_verification_payload(
    *,
    encryption_key: str,
    payload: bytes,
) -> str:
    """Encrypt an opaque verification delivery payload using Fernet."""
    if not isinstance(payload, bytes) or not payload:
        raise ValueError("Verification delivery payload must be non-empty bytes.")

    try:
        cipher = Fernet(encryption_key.encode("ascii"))
        return cipher.encrypt(payload).decode("ascii")
    except (AttributeError, UnicodeError, TypeError, ValueError) as exc:
        raise ValueError("Verification delivery encryption is unavailable.") from exc


def decrypt_verification_payload(
    *,
    encryption_key: str,
    encrypted_payload: str,
) -> bytes:
    """Decrypt a verification delivery payload using Fernet."""
    if not isinstance(encrypted_payload, str) or not encrypted_payload:
        raise ValueError("Encrypted verification delivery payload is required.")

    try:
        cipher = Fernet(encryption_key.encode("ascii"))
        return cipher.decrypt(encrypted_payload.encode("ascii"))
    except (AttributeError, UnicodeError, TypeError, ValueError, InvalidToken) as exc:
        raise ValueError("Verification delivery payload could not be decrypted.") from exc
