from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.identity import User
from app.models.taxonomy import Category, Skill
from app.models.worker import WorkerProfession, WorkerProfile, WorkerSkill
from app.models.worker_subscription import WorkerSubscriptionPeriod
from app.models.worker_subscription_refund import WorkerSubscriptionRefund
from app.schemas.public_workers import (
    PublicWorkerPage,
    PublicWorkerProfessionRead,
    PublicWorkerRead,
    PublicWorkerSkillRead,
)

WorkerSort = Literal["newest", "oldest", "relevance"]


def _now() -> datetime:
    """Return the current UTC time."""
    return datetime.now(UTC)


def _public_visibility_conditions(now: datetime):
    """Build database conditions for publicly visible worker profiles."""
    valid_subscription_period = exists(
        select(WorkerSubscriptionPeriod.id).where(
            WorkerSubscriptionPeriod.user_id == WorkerProfile.user_id,
            WorkerSubscriptionPeriod.starts_at <= now,
            (
                WorkerSubscriptionPeriod.ends_at
                + func.make_interval(
                    0,
                    0,
                    0,
                    WorkerSubscriptionPeriod.grace_period_days,
                )
            )
            > now,
            ~exists(
                select(WorkerSubscriptionRefund.id).where(
                    WorkerSubscriptionRefund.period_id == WorkerSubscriptionPeriod.id,
                    WorkerSubscriptionRefund.status.in_(("pending", "paid_out")),
                )
            ),
        )
    )

    return (
        User.account_status == "active",
        valid_subscription_period,
    )


def _active_skill_condition(skill_id: UUID):
    """Match a selected skill only when its skill and category are active."""
    return and_(
        WorkerSkill.skill_id == skill_id,
        WorkerSkill.skill_id.in_(
            select(Skill.id).where(Skill.is_active.is_(True)),
        ),
        WorkerSkill.category_id.in_(
            select(Category.id).where(Category.is_active.is_(True)),
        ),
    )


def _apply_worker_filters(
    statement,
    *,
    keyword: str | None,
    profession_category_id: UUID | None,
    skill_ids: list[UUID] | None,
    availability: str | None,
):
    """Apply public worker discovery filters."""
    if keyword:
        pattern = f"%{keyword}%"

        active_profession_match = WorkerProfile.professions.any(
            WorkerProfession.category.has(
                and_(
                    Category.is_active.is_(True),
                    Category.name.ilike(pattern),
                ),
            ),
        )

        active_skill_match = WorkerProfile.professions.any(
            and_(
                WorkerProfession.category.has(
                    Category.is_active.is_(True),
                ),
                WorkerProfession.skills.any(
                    and_(
                        WorkerSkill.skill_id.in_(
                            select(Skill.id).where(
                                Skill.is_active.is_(True),
                                Skill.name.ilike(pattern),
                            ),
                        ),
                        WorkerSkill.category_id.in_(
                            select(Category.id).where(
                                Category.is_active.is_(True),
                            ),
                        ),
                    ),
                ),
            ),
        )

        statement = statement.where(
            or_(
                WorkerProfile.display_name.ilike(pattern),
                WorkerProfile.bio.ilike(pattern),
                WorkerProfile.service_description.ilike(pattern),
                active_profession_match,
                active_skill_match,
            ),
        )

    if profession_category_id is not None:
        statement = statement.where(
            WorkerProfile.professions.any(
                and_(
                    WorkerProfession.category_id == profession_category_id,
                    WorkerProfession.category.has(
                        Category.is_active.is_(True),
                    ),
                ),
            ),
        )

    if skill_ids:
        for skill_id in set(skill_ids):
            statement = statement.where(
                WorkerProfile.professions.any(
                    and_(
                        WorkerProfession.category.has(
                            Category.is_active.is_(True),
                        ),
                        WorkerProfession.skills.any(
                            _active_skill_condition(skill_id),
                        ),
                    ),
                ),
            )

    if availability is not None:
        statement = statement.where(
            WorkerProfile.availability == availability,
        )

    return statement


def _serialize_workers(
    db: Session,
    profiles: list[WorkerProfile],
) -> list[PublicWorkerRead]:
    """Serialize profiles using only active public taxonomy entries."""
    selected_skills = [
        selected_skill
        for profile in profiles
        for profession in profile.professions
        for selected_skill in profession.skills
    ]

    skill_ids = {selected_skill.skill_id for selected_skill in selected_skills}
    category_ids = {selected_skill.category_id for selected_skill in selected_skills}

    skills_by_id: dict[UUID, Skill] = {}
    categories_by_id: dict[UUID, Category] = {}

    if skill_ids:
        skills = db.scalars(
            select(Skill).where(
                Skill.id.in_(skill_ids),
                Skill.is_active.is_(True),
            ),
        ).all()
        skills_by_id = {skill.id: skill for skill in skills}

    if category_ids:
        categories = db.scalars(
            select(Category).where(
                Category.id.in_(category_ids),
                Category.is_active.is_(True),
            ),
        ).all()
        categories_by_id = {category.id: category for category in categories}

    results: list[PublicWorkerRead] = []

    for profile in profiles:
        public_professions: list[PublicWorkerProfessionRead] = []

        for profession in profile.professions:
            profession_category = profession.category

            if not profession_category.is_active:
                continue

            public_skills: list[PublicWorkerSkillRead] = []

            for selected_skill in profession.skills:
                skill = skills_by_id.get(selected_skill.skill_id)
                skill_category = categories_by_id.get(selected_skill.category_id)

                if skill is None or skill_category is None:
                    continue

                public_skills.append(
                    PublicWorkerSkillRead(
                        category_id=skill_category.id,
                        category_name=skill_category.name,
                        skill_id=skill.id,
                        skill_name=skill.name,
                    ),
                )

            public_skills.sort(
                key=lambda item: (
                    item.category_name.casefold(),
                    item.skill_name.casefold(),
                ),
            )

            public_professions.append(
                PublicWorkerProfessionRead(
                    category_id=profession_category.id,
                    category_name=profession_category.name,
                    skills=public_skills,
                ),
            )

        public_professions.sort(
            key=lambda item: item.category_name.casefold(),
        )

        results.append(
            PublicWorkerRead(
                id=profile.id,
                display_name=profile.display_name,
                bio=profile.bio,
                service_description=profile.service_description,
                experience_years=profile.experience_years,
                availability=profile.availability,
                created_at=profile.created_at,
                updated_at=profile.updated_at,
                professions=public_professions,
            ),
        )

    return results


def _worker_loading_options():
    """Return eager-loading options needed for public worker serialization."""
    return (
        selectinload(WorkerProfile.professions).joinedload(
            WorkerProfession.category,
        ),
        selectinload(WorkerProfile.professions).selectinload(
            WorkerProfession.skills,
        ),
    )


def search_public_workers(
    db: Session,
    *,
    keyword: str | None = None,
    profession_category_id: UUID | None = None,
    skill_ids: list[UUID] | None = None,
    availability: str | None = None,
    sort: WorkerSort = "newest",
    page: int = 1,
    page_size: int = 20,
) -> PublicWorkerPage:
    """Search publicly visible workers with database pagination."""
    if page < 1:
        raise ValueError("Page must be at least 1.")

    if not 1 <= page_size <= 100:
        raise ValueError("Page size must be between 1 and 100.")

    if sort not in ("newest", "oldest", "relevance"):
        raise ValueError("Unsupported worker sorting option.")

    normalized_keyword = keyword.strip() if keyword else None

    if normalized_keyword == "":
        normalized_keyword = None

    if sort == "relevance" and normalized_keyword is None:
        raise ValueError("Relevance sorting requires a keyword.")

    now = _now()

    statement = (
        select(WorkerProfile)
        .join(User, User.id == WorkerProfile.user_id)
        .where(*_public_visibility_conditions(now))
    )

    statement = _apply_worker_filters(
        statement,
        keyword=normalized_keyword,
        profession_category_id=profession_category_id,
        skill_ids=skill_ids,
        availability=availability,
    )

    total = (
        db.scalar(
            select(func.count()).select_from(
                statement.order_by(None).subquery(),
            ),
        )
        or 0
    )

    if sort == "oldest":
        statement = statement.order_by(
            WorkerProfile.created_at.asc(),
            WorkerProfile.id.asc(),
        )
    elif sort == "relevance":
        pattern = f"%{normalized_keyword}%"

        profession_match = WorkerProfile.professions.any(
            WorkerProfession.category.has(
                and_(
                    Category.is_active.is_(True),
                    Category.name.ilike(pattern),
                ),
            ),
        )
        skill_match = WorkerProfile.professions.any(
            and_(
                WorkerProfession.category.has(Category.is_active.is_(True)),
                WorkerProfession.skills.any(
                    and_(
                        WorkerSkill.skill_id.in_(
                            select(Skill.id).where(
                                Skill.is_active.is_(True),
                                Skill.name.ilike(pattern),
                            ),
                        ),
                        WorkerSkill.category_id.in_(
                            select(Category.id).where(
                                Category.is_active.is_(True),
                            ),
                        ),
                    ),
                ),
            ),
        )

        relevance = case(
            (WorkerProfile.display_name.ilike(pattern), 0),
            (WorkerProfile.bio.ilike(pattern), 1),
            (WorkerProfile.service_description.ilike(pattern), 2),
            (profession_match, 3),
            (skill_match, 4),
            else_=5,
        )

        statement = statement.order_by(
            relevance.asc(),
            WorkerProfile.created_at.desc(),
            WorkerProfile.id.asc(),
        )
    else:
        statement = statement.order_by(
            WorkerProfile.created_at.desc(),
            WorkerProfile.id.asc(),
        )

    statement = (
        statement.options(*_worker_loading_options())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    profiles = db.scalars(statement).all()

    return PublicWorkerPage(
        items=_serialize_workers(db, profiles),
        page=page,
        page_size=page_size,
        total=total,
        pages=(total + page_size - 1) // page_size,
    )


def get_public_worker(
    db: Session,
    worker_id: UUID,
) -> PublicWorkerRead | None:
    """Retrieve one publicly visible worker by profile identifier."""
    now = _now()

    statement = (
        select(WorkerProfile)
        .join(User, User.id == WorkerProfile.user_id)
        .where(
            WorkerProfile.id == worker_id,
            *_public_visibility_conditions(now),
        )
        .options(*_worker_loading_options())
    )

    profile = db.scalar(statement)

    if profile is None:
        return None

    return _serialize_workers(db, [profile])[0]
