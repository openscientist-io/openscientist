"""
The job table's rows the web process reads and writes.
"""

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import User
from openscientist.database.models.job import Job as JobModel
from openscientist.database.models.job_share import JobShare
from openscientist.database.models.research_plan import ResearchPlan
from openscientist.database.session import thread_safe_admin_session, thread_safe_user_session
from openscientist.job.status import status_update_statement
from openscientist.job.types import (
    FINISH_EARLY_STATUSES,
    FailedPhase,
    JobKind,
    JobStatus,
    JobStatusUpdateResult,
)


@asynccontextmanager
async def _job_session(user_id: UUID | None) -> AsyncIterator[AsyncSession]:
    """The user's session when a user is given, else an admin session.

    Work for no user is system work (worker threads, queue, polls), so it runs
    through the admin login and never on the web login's own rights.
    """
    if user_id is None:
        async with thread_safe_admin_session() as session:
            yield session
        return
    async with thread_safe_user_session(user_id) as session:
        yield session


async def create_job_row(
    job_id: str,
    research_question: str,
    max_iterations: int,
    use_hypotheses: bool = False,
    investigation_mode: str = "autonomous",
    owner_id: UUID | None = None,
    short_title: str | None = None,
    description: str | None = None,
    pdb_code: str | None = None,
    space_group: str | None = None,
    llm_provider: str | None = None,
    llm_config: dict[str, Any] | None = None,
    kind: JobKind = JobKind.DISCOVERY,
    parent_job_id: UUID | None = None,
    brief: dict[str, Any] | None = None,
    plan_catalog: dict[str, Any] | None = None,
) -> JobModel:
    """Create a job in the database.

    ``plan_catalog`` is what a plan job's planner may choose from. Its
    ``research_plans`` row is inserted with the job, so that no plan job
    exists without one.
    """
    if owner_id is None and (kind is JobKind.PLAN or parent_job_id is not None):
        # The admin login an ownerless job is written with passes no ownership check.
        raise ValueError("A plan job and a job under a plan need an owner")
    if (plan_catalog is not None) != (kind is JobKind.PLAN):
        raise ValueError("A plan job, and only a plan job, is created with its catalog")
    async with _job_session(owner_id) as session:
        job = JobModel(
            id=UUID(job_id),
            owner_id=owner_id,
            kind=kind.value,
            parent_job_id=parent_job_id,
            brief=brief,
            research_question=research_question,
            short_title=short_title[:100] if short_title else None,
            description=description,
            use_hypotheses=use_hypotheses,
            investigation_mode=investigation_mode,
            status=JobStatus.PENDING.value,
            max_iterations=max_iterations,
            current_iteration=0,
            pdb_code=pdb_code,
            space_group=space_group,
            llm_provider=llm_provider,
            llm_config=llm_config,
        )
        session.add(job)
        if plan_catalog is not None:
            await session.flush()
            session.add(ResearchPlan(job_id=job.id, catalog=plan_catalog))
        await session.commit()
        await session.refresh(job)
        return job


async def get_job(job_id: str, user_id: UUID | None = None) -> JobModel | None:
    """Get a job from the database (thread-safe for worker threads).

    With user_id, RLS limits the result to what that user may see. Without it,
    this is system work and runs as the admin login.
    """
    async with _job_session(user_id) as session:
        stmt = select(JobModel).where(JobModel.id == UUID(job_id))
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def get_share_permission(job_id: str, user_id: UUID) -> str | None:
    """Return the share permission level for a user on a job.

    Returns 'view', 'edit', or None if the user has no share.
    """
    async with _job_session(user_id) as session:
        stmt = select(JobShare.permission_level).where(
            JobShare.job_id == UUID(job_id),
            JobShare.shared_with_user_id == user_id,
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()


async def set_job_status(
    job_id: str,
    status: JobStatus,
    *,
    allowed_from: Collection[JobStatus],
    error_message: str | None = None,
    failed_phase: FailedPhase | None = None,
    user_id: UUID | None = None,
    cancellation_reason: str | None = None,
) -> JobStatusUpdateResult:
    """Move the job to ``status`` if it is in one of ``allowed_from`` (thread-safe)."""
    result = JobStatusUpdateResult()
    # Only the worker moves a job to running, or a report regeneration to
    # generating_report, so this is when it takes a slot.
    stmt = status_update_statement(
        UUID(job_id),
        status,
        allowed_from=allowed_from,
        error_message=error_message,
        failed_phase=failed_phase,
        cancellation_reason=cancellation_reason,
        takes_slot=status in (JobStatus.RUNNING, JobStatus.GENERATING_REPORT),
        stamps_end=status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED),
    ).returning(JobModel)

    async with _job_session(user_id) as session:
        job = (await session.execute(stmt)).scalar_one_or_none()
        if job is None:
            return result
        result.applied = True
        await session.commit()
        await _fill_notification_target(session, job, result)

    return result


async def backfill_job_end_time(job_id: str) -> int:
    """Stamp the slot end the web now knows is real.

    The container's ending write carries no time, so the worker's poll
    stamps it the first time it sees the end, and a web-side write that
    got there first leaves the column untouched. Returns the number of
    rows stamped."""
    stmt = (
        update(JobModel)
        .where(
            JobModel.id == UUID(job_id),
            JobModel.status.in_(
                [
                    JobStatus.COMPLETED.value,
                    JobStatus.FAILED.value,
                    JobStatus.CANCELLED.value,
                ]
            ),
            JobModel.ended_at.is_(None),
        )
        .values(ended_at=func.now())
        .returning(JobModel.id)
    )
    async with _job_session(None) as session:
        stamped = (await session.execute(stmt)).scalars().all()
        await session.commit()
        return len(stamped)


async def _fill_notification_target(
    session: AsyncSession, job: JobModel, result: JobStatusUpdateResult
) -> None:
    """Copy the job fields a notification shows and the owner's ntfy settings."""
    result.owner_id = str(job.owner_id) if job.owner_id else None
    result.job_title = job.short_title or job.research_question
    result.current_iteration = job.current_iteration
    if job.owner_id:
        user_stmt = select(User.ntfy_enabled, User.ntfy_topic).where(User.id == job.owner_id)
        user_row = (await session.execute(user_stmt)).first()
        if user_row:
            result.ntfy_enabled = user_row.ntfy_enabled
            result.ntfy_topic = user_row.ntfy_topic


async def get_notification_target(job_id: str) -> JobStatusUpdateResult:
    """Notification data for a status the agent container wrote."""
    result = JobStatusUpdateResult()
    async with _job_session(None) as session:
        stmt = select(JobModel).where(JobModel.id == UUID(job_id))
        job = (await session.execute(stmt)).scalar_one_or_none()
        if job:
            await _fill_notification_target(session, job, result)
    return result


@dataclass(frozen=True)
class QueuedJob:
    """A queued job with the values the scheduler orders it by."""

    job_id: str
    owner_email: str | None
    is_priority: bool
    slot_seconds: float
    created_at: datetime
    queue_reason: str | None


_QUEUE_ORDER = """
    WITH since AS (SELECT now() - CAST(:window AS interval) AS t),
    usage AS (
        SELECT owner_id,
               sum(extract(epoch FROM coalesce(ended_at, now()) - greatest(started_at, t)))
                   AS seconds
        FROM jobs, since
        WHERE started_at IS NOT NULL AND coalesce(ended_at, now()) > t
        GROUP BY owner_id
    )
    SELECT j.id, o.email, coalesce(o.is_priority, false) AS is_priority,
           coalesce(u.seconds, 0) AS seconds, j.created_at, j.queue_reason
    FROM jobs j
    LEFT JOIN users o ON o.id = j.owner_id
    LEFT JOIN usage u ON u.owner_id = j.owner_id
    WHERE j.status = 'queued' AND NOT (j.id::text = ANY(CAST(:exclude AS text[])))
    ORDER BY coalesce(o.is_priority, false) DESC, coalesce(u.seconds, 0), j.created_at, j.id
"""


async def next_queued_job(window: timedelta, exclude: Collection[str]) -> str | None:
    """The queued job to start next, the head of :func:`queued_jobs` (thread-safe)."""
    async with _job_session(None) as session:
        job_id = await session.scalar(
            text(_QUEUE_ORDER + " LIMIT 1"), {"window": window, "exclude": list(exclude)}
        )
    return None if job_id is None else str(job_id)


async def queued_jobs(window: timedelta, exclude: Collection[str]) -> list[QueuedJob]:
    """The queued jobs in the order the scheduler starts them: a priority
    owner's job goes ahead of every other, then the owner whose jobs held a
    slot for the fewest seconds in ``window``, running ones up to now, and
    among equals the oldest job goes first. Jobs in ``exclude`` already have a
    thread (thread-safe)."""
    async with _job_session(None) as session:
        rows = await session.execute(
            text(_QUEUE_ORDER), {"window": window, "exclude": list(exclude)}
        )
        return [
            QueuedJob(
                job_id=str(row.id),
                owner_email=row.email,
                is_priority=row.is_priority,
                slot_seconds=float(row.seconds),
                created_at=row.created_at,
                queue_reason=row.queue_reason,
            )
            for row in rows
        ]


async def finished_slot_hold_quartiles(since: timedelta) -> tuple[int, float, float]:
    """How many jobs ended a slot hold within ``since``, with the lower and
    upper quartile of those holds in seconds (thread-safe)."""
    stmt = text(
        """
        SELECT count(*) AS holds,
               percentile_cont(0.25) WITHIN GROUP (ORDER BY seconds) AS low_quartile,
               percentile_cont(0.75) WITHIN GROUP (ORDER BY seconds) AS high_quartile
        FROM (
            SELECT extract(epoch FROM ended_at - started_at) AS seconds
            FROM jobs
            WHERE started_at IS NOT NULL AND ended_at > started_at
              AND ended_at > now() - CAST(:since AS interval)
        ) holds
        """
    )
    async with _job_session(None) as session:
        row = (await session.execute(stmt, {"since": since})).one()
    return int(row.holds), float(row.low_quartile or 0.0), float(row.high_quartile or 0.0)


async def list_jobs(
    status: JobStatus | None = None,
    limit: int | None = None,
    user_id: UUID | None = None,
) -> list[JobModel]:
    """List jobs from the database (thread-safe for worker threads)."""
    async with _job_session(user_id) as session:
        stmt = select(JobModel).order_by(JobModel.created_at.desc())

        if status:
            stmt = stmt.where(JobModel.status == status.value)

        if limit:
            stmt = stmt.limit(limit)

        result = await session.execute(stmt)
        return list(result.scalars().all())


async def delete_job(job_id: str, user_id: UUID | None = None) -> None:
    """Delete a job from the database (thread-safe for worker threads)."""
    async with _job_session(user_id) as session:
        stmt = select(JobModel).where(JobModel.id == UUID(job_id))
        result = await session.execute(stmt)
        job = result.scalar_one_or_none()

        if job:
            await session.delete(job)
            await session.commit()


async def cap_job_iterations(job_id: str, cap: int) -> int | None:
    """Lower the job's iterations to ``cap`` when it asks for more.

    Returns the count the job asked for when it was lowered, else None."""
    async with _job_session(None) as session:
        job = await session.get(JobModel, UUID(job_id))
        if job is None or job.max_iterations <= cap:
            return None
        asked = job.max_iterations
        await session.execute(
            update(JobModel).where(JobModel.id == job.id).values(max_iterations=cap)
        )
        await session.commit()
    return asked


async def set_queue_reason(job_id: str, reason: str | None) -> str | None:
    """Write ``reason`` as the reason a queued job waits on, None clearing it.

    Returns the previous reason, so the caller tells the first hold apart
    from a re-check of a job already waiting."""
    async with _job_session(None) as session:
        job = await session.get(JobModel, UUID(job_id))
        if job is None:
            return None
        previous = job.queue_reason
        await session.execute(
            update(JobModel).where(JobModel.id == job.id).values(queue_reason=reason)
        )
        await session.commit()
    return previous


async def request_finish_early(job_id: str, reason: str) -> bool:
    """Ask a job running or awaiting feedback to stop iterating and write its
    report, returning whether the request applied. A job awaiting feedback
    resumes, so its container's feedback wait ends and it sees the request."""
    stmt = (
        update(JobModel)
        .where(
            JobModel.id == UUID(job_id),
            JobModel.kind == JobKind.DISCOVERY,
            JobModel.status.in_([status.value for status in FINISH_EARLY_STATUSES]),
            JobModel.stop_request.is_(None),
        )
        .values(stop_request=reason, status=JobStatus.RUNNING.value)
        .returning(JobModel.id)
    )
    async with _job_session(None) as session:
        applied = (await session.execute(stmt)).scalar_one_or_none() is not None
        await session.commit()
    return applied


async def any_queued_job_held() -> bool:
    """Whether some queued job waits on a budget limit."""
    stmt = (
        select(JobModel.id)
        .where(JobModel.status == JobStatus.QUEUED.value, JobModel.queue_reason.is_not(None))
        .limit(1)
    )
    async with _job_session(None) as session:
        return (await session.scalar(stmt)) is not None
