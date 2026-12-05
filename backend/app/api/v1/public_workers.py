from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from app.api.dependencies.database import DatabaseSession
from app.schemas.public_workers import PublicWorkerPage, PublicWorkerRead
from app.services.public_workers import (
    get_public_worker,
    search_public_workers,
)

router = APIRouter()


@router.get(
    "/workers",
    response_model=PublicWorkerPage,
    summary="Search public worker profiles",
)
def list_public_workers(
    db: DatabaseSession,
    keyword: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    profession_category_id: UUID | None = None,
    skill_ids: Annotated[list[UUID] | None, Query(max_length=20)] = None,
    availability: Literal["available", "busy", "unavailable"] | None = None,
    sort: Literal["newest", "oldest", "relevance"] = "newest",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> PublicWorkerPage:
    """Search active, subscribed worker profiles using public filters."""
    if sort == "relevance" and not (keyword and keyword.strip()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Relevance sorting requires a keyword.",
        )

    try:
        return search_public_workers(
            db,
            keyword=keyword,
            profession_category_id=profession_category_id,
            skill_ids=skill_ids,
            availability=availability,
            sort=sort,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.get(
    "/workers/{worker_id}",
    response_model=PublicWorkerRead,
    summary="View a public worker profile",
)
def read_public_worker(
    worker_id: UUID,
    db: DatabaseSession,
) -> PublicWorkerRead:
    """Retrieve one active, subscribed worker profile."""
    worker = get_public_worker(db, worker_id)

    if worker is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Worker profile not found.",
        )

    return worker
