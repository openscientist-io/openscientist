"""Shared business logic for job sharing.

Both API-key and web-session routes delegate here so share authorization stays consistent.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import Select, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.api.utils import parse_uuid
from openscientist.database.models import Job, JobDataset, JobShare, User
from openscientist.database.search import contains
from openscientist.database.session import get_admin_session
from openscientist.datasets import datasets_lacking

AdminSessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


async def require_share_approval(session: AsyncSession, user_id: UUID) -> None:
    """Refuse with 403 unless the caller may start jobs, the approval gate the
    jobs INSERT policy enforces.

    Share routes call it before resolving any email, so an unapproved account
    learns nothing about which accounts exist.
    """
    if not await session.scalar(text("SELECT user_can_start_jobs(:id)"), {"id": user_id}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is pending administrator approval. You cannot share jobs yet.",
        )


async def get_owned_job(
    session: AsyncSession,
    owner_id: UUID,
    job_id: str,
    *,
    not_owned_detail: str,
) -> Job:
    """Load a job, raising 404 when missing and 403 when not owned by the caller."""
    job_uuid = parse_uuid(job_id, "job_id")
    result = await session.execute(select(Job).where(Job.id == job_uuid))
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found or you don't have access",
        )

    if job.owner_id != owner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=not_owned_detail,
        )

    return job


async def find_user_by_email(
    email: str,
    *,
    admin_session_factory: AdminSessionFactory = get_admin_session,
) -> User:
    """Resolve an active user by email through an admin-scoped session, bypassing RLS."""
    async with admin_session_factory() as admin_session:
        result = await admin_session.execute(
            select(User).where(
                User.email == email,
                User.is_active.is_(True),
            )
        )
        target_user = result.scalar_one_or_none()

    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User with email '{email}' not found",
        )

    return target_user


async def create_or_update_share(
    session: AsyncSession,
    owner_id: UUID,
    *,
    job_id: str,
    shared_with_email: str,
    permission_level: str,
    not_owned_detail: str,
    admin_session_factory: AdminSessionFactory = get_admin_session,
) -> tuple[JobShare, User]:
    """Create a job share, or update the permission if the share already exists."""
    await require_share_approval(session, owner_id)
    job = await get_owned_job(
        session,
        owner_id,
        job_id,
        not_owned_detail=not_owned_detail,
    )
    target_user = await find_user_by_email(
        shared_with_email,
        admin_session_factory=admin_session_factory,
    )

    if target_user.id == owner_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot share job with yourself",
        )

    if job.dataset_access == "picked":
        lacking = await datasets_lacking(owner_id, job.id, target_user.id)
        if lacking:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=dataset_share_notice(
                    target_user.name or target_user.email, lacking, picked=True
                ),
            )

    existing_result = await session.execute(
        select(JobShare).where(
            JobShare.job_id == job.id,
            JobShare.shared_with_user_id == target_user.id,
        )
    )
    existing_share = existing_result.scalar_one_or_none()

    if existing_share:
        existing_share.permission_level = permission_level
        await session.commit()
        await session.refresh(existing_share)
        return existing_share, target_user

    new_share = JobShare(
        job_id=job.id,
        shared_with_user_id=target_user.id,
        permission_level=permission_level,
    )
    session.add(new_share)
    await session.commit()
    await session.refresh(new_share)
    return new_share, target_user


def _job_shares_query(job_id: UUID, search: str) -> Select[tuple[JobShare, User]]:
    """The shares of the job whose recipient's name or email holds ``search``."""
    listed = (
        select(JobShare, User)
        .join(User, JobShare.shared_with_user_id == User.id)
        .where(JobShare.job_id == job_id)
    )
    if search:
        listed = listed.where(or_(contains(User.name, search), contains(User.email, search)))
    return listed


async def job_shares_page(
    job_id: UUID,
    *,
    search: str = "",
    offset: int,
    limit: int,
    admin_session_factory: AdminSessionFactory = get_admin_session,
) -> tuple[list[tuple[JobShare, User]], int]:
    """The page of a job's shares with their recipients by recipient email,
    and how many shares match ``search``, for a caller already known to own
    the job.

    Read through an admin-scoped session, because the owner's RLS session
    shows only their own user row.
    """
    listed = _job_shares_query(job_id, search)
    async with admin_session_factory() as admin_session:
        total = await admin_session.scalar(select(func.count()).select_from(listed.subquery()))
        result = await admin_session.execute(
            listed.order_by(User.email, JobShare.id).offset(offset).limit(limit)
        )
        return list(result.tuples()), total or 0


async def list_shares_for_owned_job(
    session: AsyncSession,
    owner_id: UUID,
    *,
    job_id: str,
    not_owned_detail: str,
    offset: int,
    limit: int,
    admin_session_factory: AdminSessionFactory = get_admin_session,
) -> tuple[list[tuple[JobShare, User]], int]:
    """The page of a job's shares by recipient email, and how many there are,
    after verifying ownership."""
    job = await get_owned_job(
        session,
        owner_id,
        job_id,
        not_owned_detail=not_owned_detail,
    )
    return await job_shares_page(
        job.id, offset=offset, limit=limit, admin_session_factory=admin_session_factory
    )


async def revoke_share_for_owned_job(
    session: AsyncSession,
    owner_id: UUID,
    *,
    share_id: str,
    not_owned_detail: str,
) -> None:
    """Delete a share, after verifying the caller owns its job."""
    share_uuid = parse_uuid(share_id, "share_id")
    share_result = await session.execute(select(JobShare).where(JobShare.id == share_uuid))
    share = share_result.scalar_one_or_none()

    if not share:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share not found",
        )

    job_result = await session.execute(select(Job).where(Job.id == share.job_id))
    job = job_result.scalar_one_or_none()
    if not job or job.owner_id != owner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=not_owned_detail,
        )

    await session.delete(share)
    await session.commit()


async def find_share_target_by_email(
    email: str,
    *,
    admin_session_factory: AdminSessionFactory = get_admin_session,
) -> User | None:
    """Resolve at most one active user by exact, case-insensitive email.

    Returns None when the email is empty or no active user uses it. The caller
    enforces the approval gate, which needs the caller's RLS session.
    """
    needle = email.strip().lower()
    if not needle:
        return None
    async with admin_session_factory() as admin_session:
        result = await admin_session.execute(
            select(User).where(
                func.lower(User.email) == needle,
                User.is_active.is_(True),
            )
        )
        # Two accounts may differ only by case, which the unique email index allows.
        return result.scalars().first()


def dataset_share_notice(recipient: str, lacking: list[str], *, picked: bool) -> str:
    """Explain the recipient's missing dataset access."""
    if not lacking:
        return ""
    names = ", ".join(lacking)
    if picked:
        return (
            f"{recipient} has no access to {names}, which this job uses, "
            "so the job cannot be shared with them."
        )
    return (
        f"{recipient} has no access to {names}. They can read the results, "
        "and their chat questions run without that data."
    )


async def job_public_refusal(session: AsyncSession, job: Job) -> str:
    """Explain why a job cannot be public."""
    if job.dataset_access == "picked" and await session.scalar(
        select(JobDataset.job_id).where(JobDataset.job_id == job.id).limit(1)
    ):
        return (
            "This job uses picked datasets, so only users with access to all of "
            "them can see it. It cannot be made public."
        )
    return ""


async def set_job_public(
    session: AsyncSession,
    owner_id: UUID,
    *,
    job_id: str,
    is_public: bool,
    not_owned_detail: str,
) -> Job:
    """Make an owned job readable by any signed-in user, or private again.

    Raises 403 for anyone who does not own the job, including users who cannot
    see it at all.
    """
    job_uuid = parse_uuid(job_id, "job_id")
    result = await session.execute(select(Job).where(Job.id == job_uuid))
    job = result.scalar_one_or_none()

    if job is None or job.owner_id != owner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=not_owned_detail,
        )

    if is_public:
        reason = await job_public_refusal(session, job)
        if reason:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)

    job.is_public = is_public
    await session.commit()
    await session.refresh(job)
    return job


async def viewer_has_direct_access(session: AsyncSession, job: Job, user_id: UUID) -> bool:
    """Whether the user owns the job or has it shared, as opposed to seeing it
    only because it is public."""
    if job.owner_id == user_id:
        return True
    result = await session.execute(
        select(JobShare.id).where(
            JobShare.job_id == job.id,
            JobShare.shared_with_user_id == user_id,
        )
    )
    return result.first() is not None
