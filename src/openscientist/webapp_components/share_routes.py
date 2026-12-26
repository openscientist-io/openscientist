"""Web routes for job sharing, used by the NiceGUI interface with session auth."""

import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.api.utils import DEFAULT_PAGE_LIMIT, PageLimit, PageOffset
from openscientist.auth.middleware import validate_session
from openscientist.database.models import JobShare, User
from openscientist.database.rls import set_current_user
from openscientist.database.session import get_admin_session, get_session
from openscientist.share_service import (
    create_or_update_share,
    find_share_target_by_email,
    list_shares_for_owned_job,
    require_share_approval,
    revoke_share_for_owned_job,
)

logger = logging.getLogger(__name__)

# Session-auth routes for the web UI. Excluded from the API docs.
router = APIRouter(prefix="/web/shares", include_in_schema=False)
SESSION_DEP = Depends(get_session)


class ShareCreate(BaseModel):
    """Request body for creating a job share."""

    shared_with_email: str = Field(
        ...,
        description="Email address of user to share with",
    )
    permission_level: str = Field(
        "view",
        description="Permission level: 'view' or 'edit'",
        pattern="^(view|edit)$",
    )


class ShareResponse(BaseModel):
    """Response for a job share."""

    id: str
    job_id: str
    shared_with_email: str
    shared_with_name: str
    permission_level: str


class ShareListResponse(BaseModel):
    """A page of a job's shares and the number of shares across every page."""

    shares: list[ShareResponse]
    total: int


class ShareTarget(BaseModel):
    """A resolved share target."""

    id: str
    name: str


class ShareTargetLookupResponse(BaseModel):
    """A looked-up share target; ``target`` is null when no active user uses the email."""

    target: ShareTarget | None = None


def _share_to_response(share: JobShare, target_user: User) -> ShareResponse:
    """Convert a share row and target user into a ShareResponse."""
    return ShareResponse(
        id=str(share.id),
        job_id=str(share.job_id),
        shared_with_email=target_user.email,
        shared_with_name=target_user.name,
        permission_level=share.permission_level,
    )


async def get_current_user_from_session(
    request: Request,
    session: AsyncSession = SESSION_DEP,
) -> User:
    """Resolve the signed-in user for web-session routes from the login cookie,
    validated against the database. 401 when missing, expired or deleted."""
    token = request.cookies.get("session_token")
    if token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not signed in")

    user_info = await validate_session(token)
    if user_info is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not signed in")

    user_id = UUID(user_info["user_id"])

    # The web login reads users under RLS, which shows a user only their own row.
    await set_current_user(session, user_id)
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )

    return user


CURRENT_SESSION_USER_DEP = Depends(get_current_user_from_session)


@router.post("/job/{job_id}")
async def create_share(
    job_id: str,
    share_data: ShareCreate,
    user: User = CURRENT_SESSION_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> ShareResponse:
    """Create or update a share for a job owned by the current user."""
    await set_current_user(session, user.id)

    share, target_user = await create_or_update_share(
        session,
        user.id,
        job_id=job_id,
        shared_with_email=share_data.shared_with_email,
        permission_level=share_data.permission_level,
        not_owned_detail="You can only share jobs you own",
        admin_session_factory=get_admin_session,
    )
    return _share_to_response(share, target_user)


@router.get("/job/{job_id}")
async def list_job_shares(
    job_id: str,
    limit: PageLimit = DEFAULT_PAGE_LIMIT,
    offset: PageOffset = 0,
    user: User = CURRENT_SESSION_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> ShareListResponse:
    """List a page of the shares of a job owned by the current user, by recipient email."""
    await set_current_user(session, user.id)

    shares, total = await list_shares_for_owned_job(
        session,
        user.id,
        job_id=job_id,
        not_owned_detail="You can only view shares for jobs you own",
        offset=offset,
        limit=limit,
    )
    return ShareListResponse(
        shares=[_share_to_response(share, target_user) for share, target_user in shares],
        total=total,
    )


@router.delete("/{share_id}")
async def revoke_share(
    share_id: str,
    user: User = CURRENT_SESSION_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> dict[str, Any]:
    """Revoke a share on a job owned by the caller."""
    await set_current_user(session, user.id)

    await revoke_share_for_owned_job(
        session,
        user.id,
        share_id=share_id,
        not_owned_detail="You can only revoke shares for jobs you own",
    )

    return {"status": "success"}


@router.get("/lookup")
async def lookup_share_target(
    email: str = Query(..., description="Exact email address of the share target"),
    user: User = CURRENT_SESSION_USER_DEP,
    session: AsyncSession = SESSION_DEP,
) -> ShareTargetLookupResponse:
    """Look up one share target by exact email. Empty result when no active user
    uses the email or the email is malformed."""
    await set_current_user(session, user.id)

    await require_share_approval(session, user.id)

    target = await find_share_target_by_email(
        email,
        admin_session_factory=get_admin_session,
    )

    return ShareTargetLookupResponse(
        target=ShareTarget(id=str(target.id), name=target.name) if target else None
    )
