"""Account approval and rejection on the acting admin's own session, which
Postgres checks, and the listed accounts, their CSV export and the approval
wait read from committed rows."""

from __future__ import annotations

import asyncio
import csv
import io
import time
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.admin.administrators import grant_admin, revoke_admin
from openscientist.admin.approvals import (
    UserFilter,
    admin_users_query,
    approve_users,
    ordered_users,
    own_approval_wait,
    parse_email_domains,
    recent_approval_wait,
    reject_users,
    remove_approvals,
    sign_in_providers,
    users_csv,
)
from openscientist.auth.access import user_access_allowed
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
    pending_admin: UUID


@pytest_asyncio.fixture
async def cast(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Cast]:
    """An admin, an approved member, three accounts pending for five days,
    two days and an hour, and two accounts that never count as pending, an
    inactive one and an unapproved admin. Every email holds the same tag."""
    tag = uuid4().hex[:12]
    now = datetime.now(UTC)

    def user(
        name: str,
        age: timedelta,
        *,
        approved: bool = False,
        active: bool = True,
        subdomain: str = "",
    ) -> User:
        return User(
            email=f"{name}@{subdomain}{tag}.test",
            name=f"{name} {tag}",
            created_at=now - age,
            is_approved=approved,
            is_active=active,
        )

    admin = user("admin", timedelta(days=30), approved=True)
    member = user("member", timedelta(days=20), approved=True)
    oldest = user("oldest", timedelta(days=5), subdomain="b.")
    middle = user("middle", timedelta(days=2), subdomain="c.")
    newest = user("newest", timedelta(hours=1), subdomain="A.")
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
    yield _Cast(tag, admin.id, member.id, oldest.id, middle.id, newest.id, pending_admin.id)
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


async def _listed(
    test_engine: AsyncEngine,
    cast: _Cast,
    status: UserFilter = "pending",
    sort_by: str = "waiting",
    descending: bool = True,
) -> list[UUID]:
    """The ids of the cast in ``status``, in the order ``sort_by``."""
    async with AsyncSession(test_engine) as db:
        listed = ordered_users(admin_users_query(cast.tag, status), sort_by, descending)
        return list(await db.scalars(listed.with_only_columns(User.id)))


async def test_pending_accounts_list_the_longest_waiting_first(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """Inactive accounts and admins never wait."""
    assert await _listed(test_engine, cast) == [cast.oldest, cast.middle, cast.newest]
    async with AsyncSession(test_engine) as db:
        providers = await sign_in_providers(db, [cast.oldest, cast.middle, cast.newest])
    assert providers == {cast.oldest: ("ORCID",), cast.middle: ("Google",), cast.newest: ()}


@pytest.mark.parametrize(
    ("sort_by", "descending", "expected"),
    [
        ("name", False, ["middle", "newest", "oldest"]),
        ("name", True, ["oldest", "newest", "middle"]),
        ("email", False, ["middle", "newest", "oldest"]),
        ("created_at", True, ["newest", "middle", "oldest"]),
        ("waiting", False, ["newest", "middle", "oldest"]),
        ("waiting", True, ["oldest", "middle", "newest"]),
        ("providers", False, ["newest", "middle", "oldest"]),
        ("providers", True, ["oldest", "middle", "newest"]),
    ],
)
async def test_pending_accounts_sort_by_the_chosen_column(
    cast: _Cast, test_engine: AsyncEngine, sort_by: str, descending: bool, expected: list[str]
) -> None:
    """Names, emails and domains compare without case, so the domain
    ``A.<tag>.test`` comes first, and an account with no sign-in provider
    comes before those with one."""
    ids = {"oldest": cast.oldest, "middle": cast.middle, "newest": cast.newest}
    listed = await _listed(test_engine, cast, sort_by=sort_by, descending=descending)
    assert listed == [ids[name] for name in expected]


@pytest.mark.parametrize("sort_by", ["is_priority", "is_admin"])
async def test_accounts_holding_a_flag_sort_together(
    cast: _Cast, test_engine: AsyncEngine, sort_by: str
) -> None:
    """Ties keep the order the accounts signed up."""
    signed_up = [cast.admin, cast.oldest, cast.middle, cast.newest]
    flagged = cast.middle if sort_by == "is_priority" else cast.admin
    others = [user for user in signed_up if user != flagged]
    async with AsyncSession(test_engine) as db:
        await db.execute(update(User).where(User.id == cast.middle).values(is_priority=True))
        await db.commit()
        query = admin_users_query(cast.tag, "all").where(User.id.in_(signed_up))

        async def listed(descending: bool) -> list[UUID]:
            ordered = ordered_users(query, sort_by, descending)
            return list(await db.scalars(ordered.with_only_columns(User.id)))

        assert await listed(True) == [flagged, *others]
        assert await listed(False) == [*others, flagged]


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
        "No pending or rejected account to approve",
    )
    assert await _listed(test_engine, cast) == [cast.newest]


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


async def test_an_admin_returns_approved_accounts_to_pending(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """Only the approved accounts among the ticked ones change."""
    await approve_users(cast.admin, [cast.oldest, cast.middle])
    assert await remove_approvals(cast.admin, [cast.oldest, cast.middle, cast.newest]) == (
        True,
        "Removed the approval of 2 accounts",
    )
    assert await _approval(test_engine, cast.oldest) == (False, None, False)
    assert await remove_approvals(cast.admin, [cast.oldest, uuid4()]) == (
        False,
        "No approved account to return to pending",
    )
    assert await _removal_recorded(test_engine, cast.oldest) is True
    assert await _removal_recorded(test_engine, cast.newest) is False
    await approve_users(cast.admin, [cast.oldest])
    assert await _removal_recorded(test_engine, cast.oldest) is False


async def _rejection(test_engine: AsyncEngine, user_id: UUID) -> tuple[bool, UUID | None, bool]:
    """Whether ``user_id`` is approved, who rejected it, and whether it may sign in."""
    async with AsyncSession(test_engine) as db:
        approved, rejected_by = (
            await db.execute(select(User.is_approved, User.rejected_by).where(User.id == user_id))
        ).one()
        allowed = await db.scalar(select(User.id).where(User.id == user_id, user_access_allowed()))
    return approved, rejected_by, allowed is not None


async def test_rejected_accounts_leave_the_pending_list_and_lose_access(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """Approved and pending accounts alike are rejected, and approval undoes it."""
    await approve_users(cast.admin, [cast.middle])
    assert await reject_users(cast.admin, [cast.oldest, cast.middle]) == (
        True,
        "Rejected 2 accounts",
    )
    assert await _rejection(test_engine, cast.oldest) == (False, cast.admin, False)
    assert await _rejection(test_engine, cast.middle) == (False, cast.admin, False)
    assert await _listed(test_engine, cast) == [cast.newest]
    assert set(await _listed(test_engine, cast, "rejected")) == {cast.oldest, cast.middle}
    assert await reject_users(cast.admin, [cast.oldest]) == (False, "No account left to reject")

    assert await approve_users(cast.admin, [cast.oldest]) == (True, "Approved 1 account")
    assert await _rejection(test_engine, cast.oldest) == (True, None, True)
    assert await _listed(test_engine, cast, "rejected") == [cast.middle]


async def _approval_wait(test_engine: AsyncEngine, user_id: UUID) -> timedelta | None:
    async with AsyncSession(test_engine) as db:
        return await db.scalar(select(User.approval_wait).where(User.id == user_id))


async def test_a_wait_after_a_removed_approval_counts_from_the_removal(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """Approving a rejected account records no wait, as it was not waiting."""
    await approve_users(cast.admin, [cast.oldest])
    first = await _approval_wait(test_engine, cast.oldest)
    assert first is not None and first > timedelta(days=4)

    await remove_approvals(cast.admin, [cast.oldest])
    assert await _approval_wait(test_engine, cast.oldest) is None
    assert await _listed(test_engine, cast) == [cast.middle, cast.newest, cast.oldest]
    own = await own_approval_wait(cast.oldest, datetime.now(UTC))
    assert own is not None
    assert datetime.now(UTC) - own.waiting_since < timedelta(minutes=1)

    await approve_users(cast.admin, [cast.oldest])
    again = await _approval_wait(test_engine, cast.oldest)
    assert again is not None and again < timedelta(minutes=1)

    await reject_users(cast.admin, [cast.middle])
    await approve_users(cast.admin, [cast.middle])
    assert await _approval(test_engine, cast.middle) == (True, cast.admin, True)
    assert await _approval_wait(test_engine, cast.middle) is None


async def _is_admin(test_engine: AsyncEngine, user_id: UUID) -> bool:
    async with AsyncSession(test_engine) as db:
        return await db.get(Administrator, user_id) is not None


async def test_rejecting_an_admin_removes_their_admin_rights(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """A later approval brings the account back without them."""
    assert await reject_users(cast.admin, [cast.pending_admin]) == (True, "Rejected 1 account")
    assert await _is_admin(test_engine, cast.pending_admin) is False
    assert await grant_admin(cast.admin, cast.pending_admin) == (
        False,
        "Approve the account before granting it admin rights",
    )
    assert await _is_admin(test_engine, cast.pending_admin) is False

    assert await approve_users(cast.admin, [cast.pending_admin]) == (True, "Approved 1 account")
    assert await _is_admin(test_engine, cast.pending_admin) is False


async def _race(
    test_engine: AsyncEngine,
    first: Awaitable[tuple[bool, str]],
    second: Awaitable[tuple[bool, str]],
) -> list[tuple[bool, str]]:
    """Run ``first`` and ``second`` together, both held on the admin rights
    lock until each waits for it, then released at once."""
    async with test_engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(hashtext('administrators'))"))
        both = asyncio.gather(first, second)
        deadline = time.monotonic() + 5
        while (
            await holder.scalar(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
            )
            != 2
        ):
            assert time.monotonic() < deadline, "both changes should wait for the lock"
            await asyncio.sleep(0.02)
        await holder.rollback()
    return sorted(await both)


async def test_of_two_admins_rejecting_each_other_the_second_is_refused(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    outcome = await _race(
        test_engine,
        reject_users(cast.admin, [cast.pending_admin]),
        reject_users(cast.pending_admin, [cast.admin]),
    )
    assert outcome == [
        (False, "Only admins can change account approval"),
        (True, "Rejected 1 account"),
    ]
    assert await _is_admin(test_engine, cast.admin) != await _is_admin(
        test_engine, cast.pending_admin
    )


async def test_a_rejection_racing_a_removal_of_admin_rights_leaves_one_admin(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    outcome = await _race(
        test_engine,
        reject_users(cast.admin, [cast.pending_admin]),
        revoke_admin(cast.pending_admin, cast.admin),
    )
    assert [succeeded for succeeded, _ in outcome] == [False, True]
    assert await _is_admin(test_engine, cast.admin) != await _is_admin(
        test_engine, cast.pending_admin
    )


async def test_a_member_cannot_reject_accounts(cast: _Cast, test_engine: AsyncEngine) -> None:
    assert await reject_users(cast.member, [cast.oldest]) == (
        False,
        "Only admins can change account approval",
    )
    assert await _rejection(test_engine, cast.oldest) == (False, None, True)


async def test_an_admin_cannot_reject_their_own_account(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """Postgres refuses the whole change, so the other ticked account stays too."""
    assert await reject_users(cast.admin, [cast.admin, cast.oldest]) == (
        False,
        "You cannot reject your own account",
    )
    assert await _rejection(test_engine, cast.admin) == (True, None, True)
    assert await _rejection(test_engine, cast.oldest) == (False, None, True)


async def test_the_csv_export_lists_the_users_in_order_with_formulas_defused(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """A name a spreadsheet would read as a formula gets a leading quote."""
    async with AsyncSession(test_engine) as db:
        await db.execute(update(User).where(User.id == cast.middle).values(name="=HYPERLINK(1)"))
        await db.commit()
    await reject_users(cast.admin, [cast.newest])
    listed = ordered_users(
        admin_users_query(cast.tag, "all").where(
            User.id.in_([cast.oldest, cast.middle, cast.newest])
        ),
        "created_at",
        False,
    )
    async with AsyncSession(test_engine) as db:
        exported = await users_csv(db, listed)
    rows = list(csv.reader(io.StringIO(exported)))
    assert rows[0] == [
        "Name",
        "Email",
        "Email domain",
        "Signs in with",
        "Signed up (UTC)",
        "Status",
        "Approved at (UTC)",
    ]
    assert [row[:4] + row[5:] for row in rows[1:]] == [
        [f"oldest {cast.tag}", f"oldest@b.{cast.tag}.test", f"b.{cast.tag}.test", "ORCID"]
        + ["Pending", ""],
        ["'=HYPERLINK(1)", f"middle@c.{cast.tag}.test", f"c.{cast.tag}.test", "Google"]
        + ["Pending", ""],
        [f"newest {cast.tag}", f"newest@A.{cast.tag}.test", f"a.{cast.tag}.test", ""]
        + ["Rejected", ""],
    ]
    assert all(datetime.strptime(row[4], "%Y-%m-%d %H:%M:%S") for row in rows[1:])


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
    assert await remove_approvals(cast.admin, [cast.admin]) == (
        False,
        "You cannot remove your own approval",
    )
    assert (await _approval(test_engine, cast.admin))[0] is True


async def test_the_usual_wait_is_the_median_of_recent_admin_approvals(
    cast: _Cast, test_engine: AsyncEngine
) -> None:
    """The median reads how long each account waited for its admin, so neither
    automatic approvals, nor approvals lifting a rejection, nor approvals older
    than the window count. The rows sit in 2100, after every approval another
    test makes."""
    now = datetime(2100, 1, 1, tzinfo=UTC)
    approved_at = now - timedelta(days=10)

    def approved(name: str, waited: timedelta | None, at: datetime, by: UUID | None) -> User:
        return User(
            email=f"{name}-{uuid4().hex}@{cast.tag}.test",
            name=name,
            created_at=at - timedelta(days=100),
            approved_at=at,
            approved_by=by,
            approval_wait=waited,
            is_approved=True,
        )

    hour = approved("hour", timedelta(hours=1), approved_at, cast.admin)
    rows = [
        hour,
        approved("two-days", timedelta(days=2), approved_at, cast.admin),
        approved("three-days", timedelta(days=3), approved_at, cast.admin),
        approved("automatic", None, approved_at, None),
        approved("rejected-before", None, approved_at, cast.admin),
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
