from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class PublicWorkerSchema(BaseModel):
    """Base configuration for public worker responses."""

    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
    )


class PublicWorkerSkillRead(PublicWorkerSchema):
    """Expose one active skill selected by a publicly visible worker."""

    category_id: UUID
    category_name: str
    skill_id: UUID
    skill_name: str


class PublicWorkerProfessionRead(PublicWorkerSchema):
    """Expose one active profession and its active selected skills."""

    category_id: UUID
    category_name: str
    skills: list[PublicWorkerSkillRead]


class PublicWorkerRead(PublicWorkerSchema):
    """Expose approved, non-sensitive worker profile information."""

    id: UUID
    display_name: str
    bio: str | None
    service_description: str | None
    experience_years: int | None
    availability: Literal["available", "busy", "unavailable"]
    created_at: datetime
    updated_at: datetime
    professions: list[PublicWorkerProfessionRead]


class PublicWorkerPage(BaseModel):
    """Represent one paginated public worker search result."""

    model_config = ConfigDict(extra="forbid")

    items: list[PublicWorkerRead]
    page: int
    page_size: int
    total: int
    pages: int
