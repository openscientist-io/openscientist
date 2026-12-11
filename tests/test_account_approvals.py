"""Account approval on the acting admin's own session, which Postgres checks,
and the pending accounts and approval wait read from committed rows."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.admin.approvals import (
    approve_users,
    own_approval_wait,
    parse_email_domains,
    pending_accounts,
    recent_approval_wait,
    remove_approval,
)
from openscientist.database.models import Administrator, OAuthAccount, User
from openscientist.database.session import thread_safe_user_session
from tests.db_outage import Forwarder


@dataclass(frozen=True)
class _Cast:
    tag: str
    admin: UUID
    member: UUID
    oldest: UUID
    middle: UUID
    newest: UUID


@pytest_asyncio.fixture
async def cast(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Cast]:
    """An admin, an approved member, three accounts pending for five days,
    two days and an hour, and two accounts that never count as pending, an
    inactive one and an unapproved admin. Every email holds the same tag."""
    tag = uuid4().hex[:12]
    now = datetime.now(UTC)

    def user(name: str, age: timedelta, *, approved: bool = False, active: bool = True) -> User:
        return User(
            email=f"{name}@{tag}.test",
            name=f"{name} {tag}",
            created_at=now - age,
            is_approved=approved,
            is_active=active,
        )

    admin = user("admin", timedelta(days=30), approved=True)
    member = user("member", timedelta(days=20), approved=True)
    oldest = user("oldest", timedelta(days=5))
    middle = user("middle", timedelta(days=2))
    newest = user("newest", timedelta(hours=1))
    inactive = user("inactive", timedelta(days=9), active=False)
    pending_admin = user("pendingadmin", timedelta(days=8))
    everyone = [admin, member, oldest, middle, newest, inactive, pending_admin]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(everyone)
        await db.flush()
        db.add_all(
            [
                Administrator(user_id=admin.id),
                Administrator(user_id=pending_admin.id),
                OAuthAccount(
                    user_id=oldest.id,
                    provider="orcid",
                    provider_user_id=f"orcid-{tag}",
                    email=oldest.email,
                    name=oldest.name,
                ),
                OAuthAccount(
                    user_id=middle.id,
                    provider="google",
                    provider_user_id=f"google-{tag}",
                    email=middle.email,
                    name=middle.name,
                ),
            ]
        )
        await db.commit()
    yield _Cast(tag, admin.id, member.id, oldest.id, middle.id, newest.id)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([u.id for u in everyone])))
        await db.commit()


async def _approval(test_engine: AsyncEngine, user_id: UUID) -> tuple[bool, UUID | None, bool]:
    """Whether ``user_id`` is approved, by whom, and whether the time is recorded."""
    async with AsyncSession(test_engine) as db:
        approved, approved_by, approved_at = (
            await db.execute(
                select(User.is_approved, User.approved_by, User.approved_at).where(
                    User.id == user_id
                )
            )
        ).one()
    return approved, approved_by, approved_at is not None


async def test_pending_accounts_list_the_longest_waiting_first(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        accounts, total = await pending_accounts(db, search=cast.tag, offset=0, limit=25)
        second_page, second_total = await pending_accounts(db, search=cast.tag, offset=1, limit=1)
    assert [account.id for account in accounts] == [cast.oldest, cast.middle, cast.newest]
    assert total == 3
    assert [account.providers for account in accounts] == [("ORCID",), ("Google",), ()]
    assert [account.id for account in second_page] == [cast.middle]
    assert second_total == 3


async def test_an_admin_approves_several_accounts_on_their_own_session(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    assert await approve_users(cast.admin, [cast.oldest, cast.middle]) == (
        True,
        "Approved 2 accounts",
    )
    assert await _approval(test_engine, cast.oldest) == (True, cast.admin, True)
    assert await _approval(test_engine, cast.middle) == (True, cast.admin, True)
    assert await _approval(test_engine, cast.newest) == (False, None, False)
    assert await approve_users(cast.admin, [cast.oldest]) == (
        False,
        "No pending account to approve",
    )
    async with AsyncSession(test_engine) as db:
        accounts, total = await pending_accounts(db, search=cast.tag, offset=0, limit=25)
    assert [account.id for account in accounts] == [cast.newest]
    assert total == 1


async def test_a_member_cannot_approve_accounts(cast: _Cast, test_engine: AsyncEngine) -> None:
    assert await approve_users(cast.member, [cast.oldest]) == (
        False,
        "Only admins can change account approval",
    )
    assert await _approval(test_engine, cast.oldest) == (False, None, False)


async def test_postgres_refuses_a_pending_account_approving_itself(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """The own-row update policy opens the row, and the trigger refuses the approval."""
    async with thread_safe_user_session(cast.newest) as session:
        with pytest.raises(DBAPIError) as refused:
            await session.execute(
                text("UPDATE users SET is_approved = true WHERE id = :id"), {"id": cast.newest}
            )
    assert getattr(refused.value.orig, "sqlstate", None) == "OSA03"
    assert await _approval(test_engine, cast.newest) == (False, None, False)


async def test_a_member_session_sees_no_other_account_to_approve(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    async with thread_safe_user_session(cast.member) as session:
        updated = await session.execute(
            text("UPDATE users SET is_approved = true WHERE id = :id"), {"id": cast.oldest}
        )
        await session.commit()
    assert getattr(updated, "rowcount", None) == 0
    assert await _approval(test_engine, cast.oldest) == (False, None, False)


async def test_an_admin_returns_an_account_to_pending(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    await approve_users(cast.admin, [cast.oldest])
    assert await remove_approval(cast.admin, cast.oldest) == (
        True,
        "User approval removed successfully",
    )
    assert await _approval(test_engine, cast.oldest) == (False, None, False)
    assert await remove_approval(cast.admin, cast.oldest) == (False, "User is already pending")
    assert await remove_approval(cast.admin, uuid4()) == (False, "User not found")
    assert await _removal_recorded(test_engine, cast.oldest) is True
    await approve_users(cast.admin, [cast.oldest])
    assert await _removal_recorded(test_engine, cast.oldest) is False


async def _removal_recorded(test_engine: AsyncEngine, user_id: UUID) -> bool:
    async with AsyncSession(test_engine) as db:
        removed_at = await db.scalar(select(User.approval_removed_at).where(User.id == user_id))
    return removed_at is not None


async def test_an_admin_session_changes_nothing_but_the_approval_of_another_account(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    async with thread_safe_user_session(cast.admin) as session:
        with pytest.raises(DBAPIError) as refused:
            await session.execute(
                text("UPDATE users SET ntfy_topic = :topic WHERE id = :id"),
                {"topic": f"taken-{cast.tag}", "id": cast.member},
            )
    assert getattr(refused.value.orig, "sqlstate", None) == "OSA05"
    async with AsyncSession(test_engine) as db:
        topic = await db.scalar(select(User.ntfy_topic).where(User.id == cast.member))
    assert topic != f"taken-{cast.tag}"


async def test_an_admin_cannot_remove_their_own_approval(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    assert await remove_approval(cast.admin, cast.admin) == (
        False,
        "You cannot remove your own approval",
    )
    assert (await _approval(test_engine, cast.admin))[0] is True


async def test_the_usual_wait_is_the_median_of_recent_admin_approvals(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """Automatic approvals and approvals older than the window do not count.
    The rows sit in 2100, after every approval another test makes."""
    now = datetime(2100, 1, 1, tzinfo=UTC)
    approved_at = now - timedelta(days=10)

    def approved(name: str, waited: timedelta, at: datetime, by: UUID | None) -> User:
        return User(
            email=f"{name}-{uuid4().hex}@{cast.tag}.test",
            name=name,
            created_at=at - waited,
            approved_at=at,
            approved_by=by,
            is_approved=True,
        )

    hour = approved("hour", timedelta(hours=1), approved_at, cast.admin)
    rows = [
        hour,
        approved("two-days", timedelta(days=2), approved_at, cast.admin),
        approved("three-days", timedelta(days=3), approved_at, cast.admin),
        approved("automatic", timedelta(0), approved_at, None),
        approved("long-ago", timedelta(days=20), now - timedelta(days=40), cast.admin),
    ]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(rows)
        await db.commit()
        try:
            wait = await recent_approval_wait(db, now)
            own = await own_approval_wait(cast.newest, now)
            approved_member = await own_approval_wait(cast.member, now)
            await db.execute(delete(User).where(User.id == hour.id))
            await db.commit()
            too_few = await recent_approval_wait(db, now)
        finally:
            await db.execute(delete(User).where(User.id.in_([row.id for row in rows])))
            await db.commit()
    assert wait.median == timedelta(days=2)
    assert wait.approvals == 3
    assert own is not None
    assert own.wait == wait
    assert approved_member is None
    assert too_few.median is None
    assert too_few.approvals == 2


def test_auto_approve_domains_are_parsed_lowercased_and_sorted() -> None:
    assert parse_email_domains(" Uni.Example,lab.uni.example\nuni.example ") == [
        "lab.uni.example",
        "uni.example",
    ]
    assert parse_email_domains("") == []
    assert parse_email_domains("uni.xn--p1ai") == ["uni.xn--p1ai"]


@pytest.mark.parametrize("entry", ["@uni.example", "uni", "ada@uni.example", "uni..example"])
def test_an_auto_approve_entry_that_is_not_a_domain_is_refused(entry: str) -> None:
    with pytest.raises(ValueError, match="is not an email domain"):
        parse_email_domains(entry)
