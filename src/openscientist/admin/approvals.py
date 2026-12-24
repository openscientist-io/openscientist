"""Account approval writes on the acting admin's own session, the pending
accounts, and the usual wait read from recent approvals.

The writes run as the acting user under row-level security, so Postgres
refuses them for a user who is not an admin, whatever the page checked.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    ScalarSelect,
    Select,
    Update,
    case,
    exists,
    extract,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from openscientist.admin.administrators import lock_admin_rights
from openscientist.database.models import Administrator, Job, OAuthAccount, User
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


def account_count(count: int) -> str:
    """``count`` accounts, in words."""
    return "1 account" if count == 1 else f"{count} accounts"


async def _change_accounts(
    actor_id: UUID, change: Update, refused_own: str | None = None
) -> list[UUID] | str:
    """Run the ``users`` update ``change`` on ``actor_id``'s own session,
    the ids it changed or the reason Postgres refused it, ``refused_own``
    when the change reached their own account."""
    async with thread_safe_user_session(actor_id) as session:
        await lock_admin_rights(session)
        if not await _is_admin(session):
            return _NOT_AN_ADMIN
        try:
            changed = list(
                (
                    await session.scalars(
                        change.returning(User.id).execution_options(synchronize_session=False)
                    )
                ).all()
            )
        except DBAPIError as error:
            if _sqlstate(error) == _NOT_AN_ADMIN_SQLSTATE:
                return _NOT_AN_ADMIN
            if refused_own is not None and _sqlstate(error) == _SELF_UNAPPROVAL_SQLSTATE:
                return refused_own
            raise
        await session.commit()
    return changed


async def approve_users(actor_id: UUID, user_ids: Sequence[UUID]) -> tuple[bool, str]:
    """Approve every pending or rejected account among ``user_ids``, recorded
    as approved by ``actor_id`` with how long a pending one waited, lifting
    any rejection.

    Returns:
        Tuple of (success, message)
    """
    approved = await _change_accounts(
        actor_id,
        update(User)
        .where(User.id.in_(user_ids), User.is_approved.is_(False))
        .values(
            is_approved=True,
            approved_at=func.now(),
            approved_by=actor_id,
            approval_wait=case(
                (User.rejected_at.is_(None), func.now() - User.waiting_since), else_=None
            ),
            approval_removed_at=None,
            rejected_at=None,
            rejected_by=None,
        ),
    )
    if isinstance(approved, str):
        return False, approved
    if not approved:
        return False, "No pending or rejected account to approve"
    return True, f"Approved {account_count(len(approved))}"


async def remove_approvals(actor_id: UUID, user_ids: Sequence[UUID]) -> tuple[bool, str]:
    """Return the approved accounts among ``user_ids`` to pending, marked so
    that automatic approval leaves them pending. Postgres refuses the whole
    change when it includes ``actor_id``.

    Returns:
        Tuple of (success, message)
    """
    removed = await _change_accounts(
        actor_id,
        update(User)
        .where(User.id.in_(user_ids), User.is_approved.is_(True))
        .values(
            is_approved=False,
            approved_at=None,
            approved_by=None,
            approval_wait=None,
            approval_removed_at=func.now(),
        ),
        refused_own="You cannot remove your own approval",
    )
    if isinstance(removed, str):
        return False, removed
    if not removed:
        return False, "No approved account to return to pending"
    return True, f"Removed the approval of {account_count(len(removed))}"


async def reject_users(actor_id: UUID, user_ids: Sequence[UUID]) -> tuple[bool, str]:
    """Reject the accounts among ``user_ids`` not rejected yet, recorded as
    rejected by ``actor_id``, so they cannot sign in until an admin approves
    them, and Postgres removes their admin rights. Postgres refuses the whole
    change when it includes ``actor_id``.

    Returns:
        Tuple of (success, message)
    """
    rejected = await _change_accounts(
        actor_id,
        update(User)
        .where(User.id.in_(user_ids), User.rejected_at.is_(None))
        .values(
            is_approved=False,
            approved_at=None,
            approved_by=None,
            approval_wait=None,
            rejected_at=func.now(),
            rejected_by=actor_id,
        ),
        refused_own="You cannot reject your own account",
    )
    if isinstance(rejected, str):
        return False, rejected
    if not rejected:
        return False, "No account left to reject"
    return True, f"Rejected {account_count(len(rejected))}"


UserFilter = Literal["pending", "approved", "rejected", "all"]


def admin_users_query(
    search: str, status: UserFilter, *, exclude: UUID | None = None
) -> Select[tuple[User]]:
    """The users in ``status`` whose name or email holds ``search``, without
    ``exclude``. Pending accounts are the active ones no admin approved or
    rejected, and admins never wait, as they start jobs without approval."""
    listed = select(User)
    if status == "pending":
        listed = listed.where(
            User.is_approved.is_(False),
            User.rejected_at.is_(None),
            User.is_active.is_(True),
            ~exists().where(Administrator.user_id == User.id),
        )
    elif status == "approved":
        listed = listed.where(User.is_approved.is_(True))
    elif status == "rejected":
        listed = listed.where(User.rejected_at.is_not(None))
    if exclude is not None:
        listed = listed.where(User.id != exclude)
    if search:
        listed = listed.where(contains(User.name, search) | contains(User.email, search))
    return listed


_SortExpression = ColumnElement[Any] | ScalarSelect[Any] | InstrumentedAttribute[Any]


# Each sort key's expression, and whether its order runs against the expression,
# as the longest wait began earliest.
_USER_SORT_KEYS: dict[str, tuple[_SortExpression, bool]] = {
    "name": (func.lower(User.name), False),
    "email": (func.lower(User.email), False),
    "created_at": (User.created_at, False),
    "waiting": (User.waiting_since.expression, True),
    "job_count": (
        select(func.count(Job.id)).where(Job.owner_id == User.id).scalar_subquery(),
        False,
    ),
    "providers": (
        select(
            func.coalesce(
                func.lower(
                    func.string_agg(
                        OAuthAccount.provider,
                        aggregate_order_by(literal(","), OAuthAccount.created_at),
                    )
                ),
                "",
            )
        )
        .where(OAuthAccount.user_id == User.id)
        .scalar_subquery(),
        False,
    ),
    "is_priority": (User.is_priority, False),
    "is_admin": (exists().where(Administrator.user_id == User.id), False),
}
USER_SORT_KEYS = frozenset(_USER_SORT_KEYS)


def ordered_users(
    listed: Select[tuple[User]], sort_by: str, descending: bool
) -> Select[tuple[User]]:
    """``listed`` ordered by the ``USER_SORT_KEYS`` entry ``sort_by``, ties in
    the order the accounts signed up."""
    expression, against = _USER_SORT_KEYS[sort_by]
    order = expression.desc() if descending != against else expression.asc()
    return listed.order_by(order, User.created_at, User.id)


async def sign_in_providers(
    session: AsyncSession, user_ids: Collection[UUID]
) -> dict[UUID, tuple[str, ...]]:
    """The providers each of ``user_ids`` signs in with, in the order they were linked."""
    providers: dict[UUID, list[str]] = {user_id: [] for user_id in user_ids}
    linked = await session.execute(
        select(OAuthAccount.user_id, OAuthAccount.provider)
        .where(OAuthAccount.user_id.in_(user_ids))
        .order_by(OAuthAccount.created_at)
    )
    for user_id, provider in linked.tuples():
        providers[user_id].append(provider_label(provider))
    return {user_id: tuple(names) for user_id, names in providers.items()}


def approval_status(user: User) -> str:
    """Rejected, Approved or Pending."""
    if user.rejected_at is not None:
        return "Rejected"
    return "Approved" if user.is_approved else "Pending"


USER_CSV_HEADER = (
    "Name",
    "Email",
    "Email domain",
    "Signs in with",
    "Signed up (UTC)",
    "Status",
    "Approved at (UTC)",
)


def _csv_cell(value: str) -> str:
    """``value`` with a leading quote when a spreadsheet would read it as a formula."""
    return f"'{value}" if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


def utc_text(moment: datetime | None) -> str:
    """``moment`` in UTC to the second, empty for None."""
    return "" if moment is None else moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def user_csv_cells(user: User, providers: Sequence[str]) -> tuple[str, ...]:
    """The ``USER_CSV_HEADER`` cells of ``user``, who signs in with ``providers``."""
    return (
        user.name or "",
        user.email,
        email_domain(user.email),
        ", ".join(providers),
        utc_text(user.created_at),
        approval_status(user),
        utc_text(user.approved_at),
    )


def csv_text(header: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    """``rows`` as CSV under ``header``, every cell a spreadsheet would read
    as a formula quoted."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows([_csv_cell(cell) for cell in row] for row in rows)
    return out.getvalue()


async def users_csv(session: AsyncSession, listed: Select[tuple[User]]) -> str:
    """Every user ``listed`` selects as CSV, one row each in its order, for
    writing to the accounts to check who they are."""
    users = list(await session.scalars(listed))
    providers = await sign_in_providers(session, [user.id for user in users])
    return csv_text(USER_CSV_HEADER, (user_csv_cells(user, providers[user.id]) for user in users))


@dataclass(frozen=True)
class ApprovalWait:
    """How long the accounts an admin approved in the last ``APPROVAL_WINDOW``
    waited, as the median, which is None below ``MIN_APPROVALS_FOR_ESTIMATE``."""

    median: timedelta | None
    approvals: int


async def recent_approval_wait(session: AsyncSession, now: datetime) -> ApprovalWait:
    """The wait of the recent approvals an admin made of waiting accounts.
    Automatic approvals and approvals lifting a rejection record no wait, as
    they would only hide the wait of a pending account."""
    waited = extract("epoch", User.approval_wait)
    approvals, median_seconds = (
        await session.execute(
            select(
                func.count(),
                func.percentile_cont(0.5).within_group(waited),
            ).where(
                User.approval_wait.is_not(None),
                User.approved_at >= now - APPROVAL_WINDOW,
            )
        )
    ).one()
    if approvals < MIN_APPROVALS_FOR_ESTIMATE or median_seconds is None:
        return ApprovalWait(median=None, approvals=approvals)
    return ApprovalWait(median=timedelta(seconds=float(median_seconds)), approvals=approvals)


@dataclass(frozen=True)
class PendingSummary:
    """The number of pending accounts, when the longest waiting one began
    waiting, and the recent approval wait."""

    count: int
    longest_waiting_since: datetime | None
    wait: ApprovalWait


async def pending_summary(session: AsyncSession, now: datetime) -> PendingSummary:
    """The pending accounts at a glance, for the admin page."""
    pending = admin_users_query("", "pending").with_only_columns(
        func.count(), func.min(User.waiting_since)
    )
    count, longest = (await session.execute(pending)).one()
    return PendingSummary(
        count=count, longest_waiting_since=longest, wait=await recent_approval_wait(session, now)
    )


@dataclass(frozen=True)
class OwnApprovalWait:
    """When a pending account began waiting, and the recent approval wait."""

    waiting_since: datetime
    wait: ApprovalWait


async def own_approval_wait(user_id: UUID, now: datetime) -> OwnApprovalWait | None:
    """The wait a pending account sees, or None once it is approved or gone.

    The wait reads every account's approval, so it needs the admin login,
    and it leaves only aggregates."""
    async with get_admin_session() as session:
        waiting_since = await session.scalar(
            select(User.waiting_since).where(User.id == user_id, User.is_approved.is_(False))
        )
        if waiting_since is None:
            return None
        return OwnApprovalWait(
            waiting_since=waiting_since, wait=await recent_approval_wait(session, now)
        )
