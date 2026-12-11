"""Account approval writes on the acting admin's own session, the pending
accounts, and the usual wait read from recent approvals.

The writes run as the acting user under row-level security, so Postgres
refuses them for a user who is not an admin, whatever the page checked.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, exists, extract, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import Administrator, OAuthAccount, User
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.database.session import get_admin_session, thread_safe_user_session

APPROVAL_WINDOW = timedelta(days=30)
MIN_APPROVALS_FOR_ESTIMATE = 3

_NOT_AN_ADMIN_SQLSTATE = "OSA03"
_SELF_UNAPPROVAL_SQLSTATE = "OSA04"
_NOT_AN_ADMIN = "Only admins can change account approval"

_PROVIDER_LABELS = {
    "github": "GitHub",
    "google": "Google",
    "orcid": "ORCID",
    "oidc": "OIDC",
    "mock": "Mock",
}


_DOMAIN = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})"
)


def email_domain(email: str) -> str:
    """The lower-cased part of ``email`` after its last ``@``."""
    return email.rpartition("@")[2].strip().lower()


def parse_email_domains(text: str) -> list[str]:
    """The distinct domains in comma- or whitespace-separated ``text``, sorted.

    Raises:
        ValueError: an entry is not a domain name, naming the entry.
    """
    domains = {entry.lower() for entry in re.split(r"[\s,]+", text) if entry}
    for domain in sorted(domains):
        if not _DOMAIN.fullmatch(domain):
            raise ValueError(f"{domain!r} is not an email domain such as example.edu.")
    return sorted(domains)


def auto_approves(email: str, email_verified: bool | None, domains: Collection[str]) -> bool:
    """Whether a sign-in with ``email`` is approved by the domain list, which
    only a provider-verified address can match."""
    return email_verified is True and "@" in email and email_domain(email) in domains


def provider_label(provider: str) -> str:
    """The name a sign-in provider goes by on the page."""
    return _PROVIDER_LABELS.get(provider, provider)


def describe_wait(wait: timedelta) -> str:
    """``wait`` in hours below two days and in days from there."""
    hours = wait.total_seconds() / 3600
    if hours < 1:
        return "less than an hour"
    if hours < 48:
        whole_hours = round(hours)
        return "1 hour" if whole_hours == 1 else f"{whole_hours} hours"
    return f"{round(hours / 24)} days"


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


async def _is_admin(session: AsyncSession) -> bool:
    return bool(await session.scalar(select(func.current_user_is_admin())))


async def approve_users(actor_id: UUID, user_ids: Sequence[UUID]) -> tuple[bool, str]:
    """Approve every pending account among ``user_ids``, recorded as approved by ``actor_id``.

    Returns:
        Tuple of (success, message)
    """
    async with thread_safe_user_session(actor_id) as session:
        if not await _is_admin(session):
            return False, _NOT_AN_ADMIN
        try:
            approved = (
                await session.scalars(
                    update(User)
                    .where(User.id.in_(user_ids), User.is_approved.is_(False))
                    .values(
                        is_approved=True,
                        approved_at=func.now(),
                        approved_by=actor_id,
                        approval_removed_at=None,
                    )
                    .returning(User.id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
        except DBAPIError as error:
            if _sqlstate(error) == _NOT_AN_ADMIN_SQLSTATE:
                return False, _NOT_AN_ADMIN
            raise
        await session.commit()
    if not approved:
        return False, "No pending account to approve"
    if len(approved) == 1:
        return True, "Approved 1 account"
    return True, f"Approved {len(approved)} accounts"


async def remove_approval(actor_id: UUID, user_id: UUID) -> tuple[bool, str]:
    """Return ``user_id`` to pending, never ``actor_id`` itself, marked so that
    automatic approval leaves it pending.

    Returns:
        Tuple of (success, message)
    """
    async with thread_safe_user_session(actor_id) as session:
        if not await _is_admin(session):
            return False, _NOT_AN_ADMIN
        try:
            removed = await session.scalar(
                update(User)
                .where(User.id == user_id, User.is_approved.is_(True))
                .values(
                    is_approved=False,
                    approved_at=None,
                    approved_by=None,
                    approval_removed_at=func.now(),
                )
                .returning(User.id)
                .execution_options(synchronize_session=False)
            )
        except DBAPIError as error:
            if _sqlstate(error) == _NOT_AN_ADMIN_SQLSTATE:
                return False, _NOT_AN_ADMIN
            if _sqlstate(error) == _SELF_UNAPPROVAL_SQLSTATE:
                return False, "You cannot remove your own approval"
            raise
        if removed is None:
            known = await session.scalar(select(User.id).where(User.id == user_id))
            return False, "User not found" if known is None else "User is already pending"
        await session.commit()
    return True, "User approval removed successfully"


def pending_users_query(search: str) -> Select[tuple[User]]:
    """The active accounts waiting for approval whose name or email holds ``search``.
    Admins start jobs without approval, so they never wait."""
    listed = select(User).where(
        User.is_approved.is_(False),
        User.is_active.is_(True),
        ~exists().where(Administrator.user_id == User.id),
    )
    if search:
        listed = listed.where(contains(User.name, search) | contains(User.email, search))
    return listed


@dataclass(frozen=True)
class PendingAccount:
    """An account waiting for approval, with the providers it signs in with."""

    id: UUID
    name: str
    email: str
    signed_up_at: datetime
    providers: tuple[str, ...]


async def pending_accounts(
    session: AsyncSession, *, search: str, offset: int, limit: int
) -> tuple[list[PendingAccount], int]:
    """One page of the pending accounts, the longest waiting first, and their total."""
    listed = pending_users_query(search)
    total = await count_rows(session, listed)
    users = list(
        await session.scalars(listed.order_by(User.created_at, User.id).offset(offset).limit(limit))
    )
    providers: dict[UUID, list[str]] = {user.id: [] for user in users}
    linked = await session.execute(
        select(OAuthAccount.user_id, OAuthAccount.provider)
        .where(OAuthAccount.user_id.in_(providers))
        .order_by(OAuthAccount.created_at)
    )
    for user_id, provider in linked.tuples():
        providers[user_id].append(provider_label(provider))
    accounts = [
        PendingAccount(
            id=user.id,
            name=user.name,
            email=user.email,
            signed_up_at=user.created_at,
            providers=tuple(providers[user.id]),
        )
        for user in users
    ]
    return accounts, total


@dataclass(frozen=True)
class ApprovalWait:
    """How long the accounts an admin approved in the last ``APPROVAL_WINDOW``
    waited, as the median, which is None below ``MIN_APPROVALS_FOR_ESTIMATE``."""

    median: timedelta | None
    approvals: int


async def recent_approval_wait(session: AsyncSession, now: datetime) -> ApprovalWait:
    """The wait of the recent approvals an admin made. Automatic approvals
    never waited, so they would only hide the wait of a pending account."""
    waited = extract("epoch", User.approved_at - User.created_at)
    approvals, median_seconds = (
        await session.execute(
            select(
                func.count(),
                func.percentile_cont(0.5).within_group(waited),
            ).where(
                User.approved_by.is_not(None),
                User.approved_at >= now - APPROVAL_WINDOW,
            )
        )
    ).one()
    if approvals < MIN_APPROVALS_FOR_ESTIMATE or median_seconds is None:
        return ApprovalWait(median=None, approvals=approvals)
    return ApprovalWait(median=timedelta(seconds=float(median_seconds)), approvals=approvals)


@dataclass(frozen=True)
class PendingSummary:
    """The number of pending accounts, when the longest waiting one signed
    up, and the recent approval wait."""

    count: int
    oldest_signed_up_at: datetime | None
    wait: ApprovalWait


async def pending_summary(session: AsyncSession, now: datetime) -> PendingSummary:
    """The pending accounts at a glance, for the admin page."""
    pending = pending_users_query("").subquery()
    count, oldest = (
        await session.execute(select(func.count(), func.min(pending.c.created_at)))
    ).one()
    return PendingSummary(
        count=count, oldest_signed_up_at=oldest, wait=await recent_approval_wait(session, now)
    )


@dataclass(frozen=True)
class OwnApprovalWait:
    """When a pending account signed up, and the recent approval wait."""

    signed_up_at: datetime
    wait: ApprovalWait


async def own_approval_wait(user_id: UUID, now: datetime) -> OwnApprovalWait | None:
    """The wait a pending account sees, or None once it is approved or gone.

    The wait reads every account's approval, so it needs the admin login,
    and it leaves only aggregates."""
    async with get_admin_session() as session:
        signed_up_at = await session.scalar(
            select(User.created_at).where(User.id == user_id, User.is_approved.is_(False))
        )
        if signed_up_at is None:
            return None
        return OwnApprovalWait(
            signed_up_at=signed_up_at, wait=await recent_approval_wait(session, now)
        )
