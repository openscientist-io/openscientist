"""Reads and writes of ``research_plans`` and of the jobs under a plan job."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, update

from openscientist.database.models import Job, ResearchPlan
from openscientist.database.session import async_session_local, thread_safe_user_session
from openscientist.osai.plan import Catalog, PlanSpec

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredPlan:
    catalog: Catalog
    #: What OSAI submitted, None while it has not.
    proposed: PlanSpec | None
    #: The owner's version, None until first saved.
    edited: PlanSpec | None
    #: When the row last changed, which a save names so that it does not
    #: overwrite a change it has not seen.
    version: datetime
    #: A stored plan could not be read, so it is shown as absent.
    unreadable: bool = False

    @property
    def current(self) -> PlanSpec | None:
        """The plan the form shows."""
        return self.edited or self.proposed


def _plan(value: dict[str, Any] | None, job_id: UUID, column: str) -> tuple[PlanSpec | None, bool]:
    """The stored plan and whether it was unreadable. The plan job's container
    can write ``proposed`` without the tool that checks it, and a plan stored
    by an earlier version may no longer fit."""
    if not value:
        return None, False
    try:
        return PlanSpec.model_validate(value), False
    except ValidationError as error:
        logger.warning(
            "The %s plan of job %s is unreadable: %d errors",
            column,
            job_id,
            error.error_count(),
        )
        return None, True


def _stored(row: ResearchPlan) -> StoredPlan:
    proposed, proposed_bad = _plan(row.proposed, row.job_id, "proposed")
    edited, edited_bad = _plan(row.edited, row.job_id, "edited")
    return StoredPlan(
        catalog=Catalog.model_validate(row.catalog),
        proposed=proposed,
        edited=edited,
        version=row.updated_at,
        unreadable=proposed_bad or edited_bad,
    )


async def load_plan(job_id: UUID, user_id: UUID) -> StoredPlan | None:
    """The plan of ``job_id`` as ``user_id`` may read it, or None."""
    async with thread_safe_user_session(user_id) as session:
        row = (
            await session.execute(select(ResearchPlan).where(ResearchPlan.job_id == job_id))
        ).scalar_one_or_none()
    return _stored(row) if row is not None else None


async def save_edited_plan(
    job_id: UUID, user_id: UUID, plan: PlanSpec | None, *, version: datetime
) -> datetime | None:
    """Store the owner's version of the plan, or drop it with None so that the
    plan is OSAI's proposal again.

    ``version`` is the one the owner's page loaded. Returns the new version,
    or None when the row changed since or ``user_id`` may not edit it.
    """
    async with thread_safe_user_session(user_id) as session:
        result = await session.execute(
            update(ResearchPlan)
            .where(ResearchPlan.job_id == job_id, ResearchPlan.updated_at == version)
            .values(edited=plan.model_dump(mode="json") if plan is not None else None)
            .returning(ResearchPlan.updated_at)
        )
        saved = result.scalar_one_or_none()
        if saved is None:
            await session.rollback()
            return None
        await session.commit()
        return saved


async def load_plan_in_container(job_id: UUID) -> StoredPlan | None:
    """The plan of the job this container runs."""
    async with async_session_local() as session:
        row = (
            await session.execute(select(ResearchPlan).where(ResearchPlan.job_id == job_id))
        ).scalar_one_or_none()
        return _stored(row) if row is not None else None


async def record_proposed_plan(job_id: UUID, plan: PlanSpec) -> bool:
    """Store the plan OSAI submits, from the plan job's container. False when
    the job has no plan row."""
    async with async_session_local() as session:
        result = await session.execute(
            update(ResearchPlan)
            .where(ResearchPlan.job_id == job_id)
            .values(proposed=plan.model_dump(mode="json"))
            .returning(ResearchPlan.id)
        )
        saved = result.scalar_one_or_none() is not None
        await session.commit()
        return saved


async def jobs_under_plan(plan_job_id: UUID, user_id: UUID) -> list[Job]:
    """The jobs launched from the plan that ``user_id`` may see, oldest first."""
    async with thread_safe_user_session(user_id) as session:
        result = await session.execute(
            select(Job).where(Job.parent_job_id == plan_job_id).order_by(Job.created_at, Job.id)
        )
        return list(result.scalars().all())
