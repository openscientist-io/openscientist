"""Deleting a user account with everything the user owns."""

from contextlib import suppress
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import Administrator, Job, ReviewToken, User, UserFeedback
from openscientist.database.session import get_admin_session
from openscientist.job.types import JobStatus

if TYPE_CHECKING:
    from openscientist.job_manager import JobManager

ADMINISTRATOR_REFUSAL = (
    "Administrators cannot delete their own account. "
    "Another administrator has to remove your admin rights first."
)


class AdministratorAccountError(Exception):
    """An administrator's account was to be deleted."""

    def __init__(self) -> None:
        super().__init__(ADMINISTRATOR_REFUSAL)


async def remove_user(session: AsyncSession, user: User) -> None:
    """Delete ``user`` in ``session`` without committing.

    Reviewers who redeemed a review token the user created are disabled, and
    the review tokens the user redeemed are deactivated."""
    await session.execute(
        update(User)
        .where(
            User.id.in_(
                select(ReviewToken.redeemed_by_id).where(ReviewToken.created_by_id == user.id)
            )
        )
        .values(is_active=False)
    )
    await session.execute(
        update(ReviewToken).where(ReviewToken.redeemed_by_id == user.id).values(is_active=False)
    )
    await session.delete(user)


async def delete_account(user_id: UUID, job_manager: "JobManager") -> None:
    """Delete the user's jobs with their files and containers, the feedback
    they sent and the user row, whose sessions, API keys, logins and shares
    go with it, and stop their runs on other users' jobs that mount a dataset.
    Cost records stay without the user.

    Raises:
        AdministratorAccountError: The user is an administrator.
    """
    async with get_admin_session() as session:
        user = await lock_user_without_jobs(session, user_id, job_manager)
        if user is None:
            return
        await session.execute(delete(UserFeedback).where(UserFeedback.user_id == user_id))
        await remove_user(session, user)
        await session.commit()
    await job_manager.stop_dataset_runs("Stopped because its user was deleted", user_id=user_id)


async def lock_user_without_jobs(
    session: AsyncSession, user_id: UUID, job_manager: "JobManager"
) -> User | None:
    """Delete the user's jobs with their files and containers, cancelling those
    that have not ended, and lock the user row in ``session``, so no job can be
    created for them until it commits. None when the user is gone.

    Raises:
        AdministratorAccountError: The user is an administrator.
    """
    await _refuse_administrator(session, user_id)
    while True:
        jobs = (
            await session.execute(select(Job.id, Job.status).where(Job.owner_id == user_id))
        ).all()
        await session.commit()  # holds no transaction or lock while jobs are torn down
        for job_id, status in jobs:
            if JobStatus(status) in job_manager.ACTIVE_STATUSES:
                with suppress(ValueError):  # the job ended meanwhile
                    await job_manager.cancel_job(str(job_id))
            await job_manager.delete_job(str(job_id))
        # A job insert checks its owner key under a lock this row lock holds back.
        user: User | None = await session.scalar(
            select(User).where(User.id == user_id).with_for_update()
        )
        if user is None:
            return None
        if not await session.scalar(select(exists().where(Job.owner_id == user_id))):
            await _refuse_administrator(session, user_id)
            return user


async def _refuse_administrator(session: AsyncSession, user_id: UUID) -> None:
    if await session.scalar(select(exists().where(Administrator.user_id == user_id))):
        raise AdministratorAccountError
