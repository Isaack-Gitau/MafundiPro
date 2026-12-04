from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.core.verification_security import (
    decrypt_verification_payload,
    encrypt_verification_payload,
    generate_verification_code,
    hash_verification_code,
    verify_verification_code,
)

SECRET_KEY = "test-authentication-secret-for-verification"
ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
CODE = "042819"


@pytest.fixture
def challenge_context() -> dict:
    return {
        "challenge_id": uuid4(),
        "user_id": uuid4(),
        "channel": "whatsapp",
        "purpose": "registration",
        "destination": "+254712345678",
    }


def hash_code(context: dict, code: str = CODE) -> str:
    return hash_verification_code(
        secret_key=SECRET_KEY,
        **context,
        code=code,
    )


def verify_code(context: dict, expected_hash: str, code: str = CODE) -> bool:
    return verify_verification_code(
        secret_key=SECRET_KEY,
        expected_hash=expected_hash,
        **context,
        code=code,
    )


def test_generated_verification_codes_are_six_digits() -> None:
    codes = [generate_verification_code() for _ in range(100)]

    assert all(len(code) == 6 and code.isascii() and code.isdigit() for code in codes)


def test_generated_verification_codes_preserve_leading_zeroes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.core.verification_security.secrets.randbelow",
        lambda upper_bound: 7,
    )

    assert generate_verification_code() == "000007"


def test_verification_code_hash_is_sha256_hex(challenge_context: dict) -> None:
    digest = hash_code(challenge_context)

    assert len(digest) == 64
    assert all(character in "0123456789abcdef" for character in digest)


def test_correct_verification_code_is_accepted(challenge_context: dict) -> None:
    digest = hash_code(challenge_context)

    assert verify_code(challenge_context, digest) is True


def test_incorrect_verification_code_is_rejected(challenge_context: dict) -> None:
    digest = hash_code(challenge_context)

    assert verify_code(challenge_context, digest, "999999") is False


@pytest.mark.parametrize(
    "changed_field",
    [
        "challenge_id",
        "user_id",
        "channel",
        "purpose",
        "destination",
    ],
)
def test_verification_digest_is_bound_to_challenge_context(
    challenge_context: dict,
    changed_field: str,
) -> None:
    digest = hash_code(challenge_context)
    changed_context = dict(challenge_context)

    if changed_field in {"challenge_id", "user_id"}:
        changed_context[changed_field] = uuid4()
    else:
        changed_context[changed_field] = f"changed-{changed_field}"

    assert verify_code(changed_context, digest) is False


def test_verification_digest_is_bound_to_secret(challenge_context: dict) -> None:
    digest = hash_code(challenge_context)

    result = verify_verification_code(
        secret_key="a-different-authentication-secret",
        expected_hash=digest,
        **challenge_context,
        code=CODE,
    )

    assert result is False


@pytest.mark.parametrize(
    "code",
    [
        "",
        "12345",
        "1234567",
        "12A456",
        "１２３４５６",
    ],
)
def test_hashing_rejects_invalid_verification_codes(
    challenge_context: dict,
    code: str,
) -> None:
    with pytest.raises(ValueError):
        hash_code(challenge_context, code)


@pytest.mark.parametrize(
    "secret_key",
    [
        "",
        None,
    ],
)
def test_hashing_rejects_missing_hmac_secret(
    challenge_context: dict,
    secret_key: str | None,
) -> None:
    with pytest.raises(ValueError):
        hash_verification_code(
            secret_key=secret_key,
            **challenge_context,
            code=CODE,
        )


@pytest.mark.parametrize(
    "expected_hash",
    [
        "",
        "not-a-digest",
        "a" * 63,
        "g" * 64,
        None,
    ],
)
def test_verification_rejects_malformed_stored_digest(
    challenge_context: dict,
    expected_hash: str | None,
) -> None:
    assert verify_code(challenge_context, expected_hash) is False


def test_delivery_payload_round_trip() -> None:
    payload = b'{"channel":"whatsapp","destination":"+254712345678","code":"042819"}'

    encrypted = encrypt_verification_payload(
        encryption_key=ENCRYPTION_KEY,
        payload=payload,
    )

    assert encrypted != payload.decode("ascii")
    assert (
        decrypt_verification_payload(
            encryption_key=ENCRYPTION_KEY,
            encrypted_payload=encrypted,
        )
        == payload
    )


def test_encryption_uses_randomized_ciphertext() -> None:
    payload = b'{"code":"042819"}'

    first = encrypt_verification_payload(
        encryption_key=ENCRYPTION_KEY,
        payload=payload,
    )
    second = encrypt_verification_payload(
        encryption_key=ENCRYPTION_KEY,
        payload=payload,
    )

    assert first != second


def test_payload_cannot_be_decrypted_with_another_key() -> None:
    encrypted = encrypt_verification_payload(
        encryption_key=ENCRYPTION_KEY,
        payload=b'{"code":"042819"}',
    )
    another_key = Fernet.generate_key().decode("ascii")

    with pytest.raises(ValueError, match="could not be decrypted"):
        decrypt_verification_payload(
            encryption_key=another_key,
            encrypted_payload=encrypted,
        )


def test_tampered_payload_is_rejected() -> None:
    encrypted = encrypt_verification_payload(
        encryption_key=ENCRYPTION_KEY,
        payload=b'{"code":"042819"}',
    )
    tampered = encrypted[:-1] + ("A" if encrypted[-1] != "A" else "B")

    with pytest.raises(ValueError, match="could not be decrypted"):
        decrypt_verification_payload(
            encryption_key=ENCRYPTION_KEY,
            encrypted_payload=tampered,
        )


@pytest.mark.parametrize("payload", [b"", None, "plaintext"])
def test_encryption_rejects_invalid_payload(payload: bytes | str | None) -> None:
    with pytest.raises(ValueError):
        encrypt_verification_payload(
            encryption_key=ENCRYPTION_KEY,
            payload=payload,
        )


def test_encryption_rejects_invalid_key() -> None:
    with pytest.raises(ValueError, match="encryption is unavailable"):
        encrypt_verification_payload(
            encryption_key="invalid-fernet-key",
            payload=b"verification payload",
        )


def test_decryption_rejects_invalid_key() -> None:
    with pytest.raises(ValueError, match="could not be decrypted"):
        decrypt_verification_payload(
            encryption_key="invalid-fernet-key",
            encrypted_payload="not-encrypted",
        )
