from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import User


class AccountEligibilityError(Exception):
    """Base exception for account eligibility failures."""


class AccountNotEligibleError(AccountEligibilityError):
    """Raised when an account is missing or inactive."""


class VerificationRequiredError(AccountEligibilityError):
    """Raised when an active account has not verified either contact channel."""


class PhoneVerificationRequiredError(AccountEligibilityError):
    """Raised when an active account has not verified its phone number."""


def require_verified_account(db: Session, user_id: UUID) -> User:
    """Require an existing, active account with a verified phone number or email."""
    user = db.scalar(select(User).where(User.id == user_id))

    if user is None or user.account_status != "active":
        raise AccountNotEligibleError("The account is not eligible for this operation.")

    if user.phone_verified_at is None and user.email_verified_at is None:
        raise VerificationRequiredError(
            "Verify your phone number or email address before using this feature."
        )

    return user


def require_phone_verified_account(db: Session, user_id: UUID) -> User:
    """Require an existing, active account with a verified phone number."""
    user = db.scalar(select(User).where(User.id == user_id))

    if user is None or user.account_status != "active":
        raise AccountNotEligibleError("The account is not eligible for this operation.")

    if user.phone_verified_at is None:
        raise PhoneVerificationRequiredError("Verify your phone number before using this feature.")

    return user
