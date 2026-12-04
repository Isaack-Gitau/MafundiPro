from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.schemas.auth import AuthSchema


class RegistrationVerificationCreate(AuthSchema):
    """Validate a registration verification challenge response."""

    challenge_id: UUID
    code: str = Field(pattern=r"^[0-9]{6}$")


class RegistrationVerificationRead(AuthSchema):
    """Expose safe account state after successful registration verification."""

    model_config = {"from_attributes": True}

    id: UUID
    account_status: Literal["active"]
    registration_verification_channel: Literal["whatsapp", "email"]
    phone_verified_at: datetime | None
    email_verified_at: datetime | None
