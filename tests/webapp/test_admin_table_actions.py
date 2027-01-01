"""Acting on the ticked rows of an admin table keeps the table, with the
remaining rows, on screen and names the rows that stayed."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Job, ReviewToken, Session, User
from openscientist.webapp_components.pages.admin import (
    render_orphaned_jobs_panel,
    render_review_tokens_panel,
    render_users_panel,
)
from tests.db_outage import Forwarder
from tests.webapp.conftest import tick


@dataclass(frozen=True)
class AdminWorld:
    """A signed-in administrator, two other users and two of the admin's review tokens."""

    admin: UUID
    token: str
    doomed_user: str
    kept_user: str
    doomed_review_token: str
    kept_review_token: str


@pytest_asyncio.fixture
async def admin_world(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[AdminWorld]:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(email=f"admin-{uuid4().hex}@tables.test", name="Admin", is_approved=True)
        doomed = User(email=f"doomed-{uuid4().hex}@tables.test", name="Doomed")
        kept = User(email=f"kept-{uuid4().hex}@tables.test", name="Kept")
        db.add_all([admin, doomed, kept])
        await db.flush()
        login, token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        doomed_review = ReviewToken(
            token_hash=uuid4().hex, label="Doomed reviewer", created_by_id=admin.id
        )
        kept_review = ReviewToken(
            token_hash=uuid4().hex, label="Kept reviewer", created_by_id=admin.id
        )
        db.add_all([Administrator(user_id=admin.id), login, doomed_review, kept_review])
        await db.commit()
    yield AdminWorld(
        admin=admin.id,
        token=token,
        doomed_user=str(doomed.id),
        kept_user=str(kept.id),
        doomed_review_token=str(doomed_review.id),
        kept_review_token=str(kept_review.id),
    )
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(ReviewToken).where(ReviewToken.created_by_id == admin.id))
        await db.execute(delete(User).where(User.id.in_([admin.id, doomed.id, kept.id])))
        await db.commit()


def _rows(browser: SimulatedBrowser) -> dict[str, dict[str, Any]]:
    return {str(row["id"]): row for table in browser.find(ui.table).elements for row in table.rows}


async def _rows_once(
    browser: SimulatedBrowser, holds: Callable[[dict[str, dict[str, Any]]], bool]
) -> dict[str, dict[str, Any]]:
    """The table rows by id once ``holds`` accepts them, as a reload updates
    the table in place after the confirmation shows."""
    deadline = time.monotonic() + 5
    while not holds(rows := _rows(browser)):
        assert time.monotonic() < deadline, "the table never reloaded"
        await asyncio.sleep(0.02)
    return rows


@pytest.mark.asyncio
async def test_deleting_a_user_keeps_the_other_users_listed(admin_world: AdminWorld) -> None:
    async with user_simulation(root=render_users_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        [table] = browser.find(ui.table).elements
        doomed = [row for row in table.rows if row["id"] == admin_world.doomed_user]
        browser.find(ui.table).trigger(
            "selection", {"added": True, "rows": doomed, "keys": [admin_world.doomed_user]}
        )
        browser.find(marker="delete-ticked").click()
        await browser.should_see("Delete 1 account?", retries=50)
        browser.find(kind=ui.input, content="to confirm").type(doomed[0]["email"])
        browser.find(kind=ui.button, content="Delete 1 account").click()
        await browser.should_see("Deleted 1 account", retries=50)
        rows = await _rows_once(browser, lambda rows: admin_world.doomed_user not in rows)
        assert admin_world.kept_user in rows


def _enabled(browser: SimulatedBrowser, marker: str) -> bool:
    [button] = browser.find(kind=ui.button, marker=marker).elements
    return bool(button.enabled)


async def _unticked(browser: SimulatedBrowser, marker: str) -> None:
    """Wait until no row of the table marked ``marker`` is ticked any more."""
    [table] = browser.find(kind=ui.table, marker=marker).elements
    deadline = time.monotonic() + 5
    while table.selected:
        assert time.monotonic() < deadline, f"still ticked: {table.selected}"
        await asyncio.sleep(0.02)


async def _demote(test_engine: AsyncEngine, admin_id: UUID) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Administrator).where(Administrator.user_id == admin_id))
        await db.commit()


async def _active_tokens(test_engine: AsyncEngine, admin_id: UUID) -> set[str]:
    async with AsyncSession(test_engine) as db:
        return set(
            await db.scalars(
                select(ReviewToken.label).where(
                    ReviewToken.created_by_id == admin_id, ReviewToken.is_active
                )
            )
        )


@pytest.mark.asyncio
async def test_revoking_ticked_review_tokens_names_the_one_that_stayed(
    admin_world: AdminWorld, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        gone = ReviewToken(
            token_hash=uuid4().hex, label="Gone reviewer", created_by_id=admin_world.admin
        )
        spent = ReviewToken(
            token_hash=uuid4().hex,
            label="Spent reviewer",
            created_by_id=admin_world.admin,
            is_active=False,
        )
        db.add_all([gone, spent])
        await db.commit()
    async with user_simulation(root=render_review_tokens_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        rows = await _rows_once(browser, lambda rows: str(spent.id) in rows)
        tick(browser, "review-tokens", rows[str(spent.id)])
        assert not _enabled(browser, "revoke-tokens")
        tick(
            browser,
            "review-tokens",
            rows[admin_world.doomed_review_token],
            rows[str(gone.id)],
            rows[str(spent.id)],
            {"id": "no-id", "label": "Forged", "can_revoke": True},
        )
        browser.find(marker="revoke-tokens").click()
        await browser.should_see("Revoke these 2 review tokens?", retries=50)
        await browser.should_see(kind=ui.item_label, content="Doomed reviewer")
        await browser.should_see(kind=ui.item_label, content="Gone reviewer")
        await browser.should_not_see(kind=ui.item_label, content="Spent reviewer")
        await browser.should_not_see(kind=ui.item_label, content="Forged")
        await browser.should_see("Their links stop working and the reviewers' open sessions end.")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(ReviewToken).where(ReviewToken.id == gone.id))
            await db.commit()
        browser.find(kind=ui.button, content="Revoke 2 review tokens").click()
        await browser.should_see(
            'Revoked 1 review token. Could not revoke "Gone reviewer"', retries=50
        )
        rows = await _rows_once(
            browser, lambda rows: not rows[admin_world.doomed_review_token]["can_revoke"]
        )
        assert rows[admin_world.kept_review_token]["can_revoke"]
        await _unticked(browser, "review-tokens")
    assert await _active_tokens(test_engine, admin_world.admin) == {"Kept reviewer"}


@pytest.mark.asyncio
async def test_an_admin_demoted_before_confirming_revokes_no_review_token(
    admin_world: AdminWorld, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_review_tokens_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        rows = _rows(browser)
        tick(browser, "review-tokens", rows[admin_world.doomed_review_token])
        browser.find(marker="revoke-tokens").click()
        await browser.should_see("Revoke this review token?", retries=50)
        await _demote(test_engine, admin_world.admin)
        browser.find(kind=ui.button, content="Revoke 1 review token").click()
        await browser.should_see("Your admin session is no longer valid", retries=50)
    assert await _active_tokens(test_engine, admin_world.admin) == {
        "Doomed reviewer",
        "Kept reviewer",
    }


@pytest.mark.asyncio
async def test_revoking_tokens_that_all_went_away_opens_no_dialog(
    admin_world: AdminWorld, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_review_tokens_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        doomed = admin_world.doomed_review_token
        tick(browser, "review-tokens", _rows(browser)[doomed])
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(ReviewToken).where(ReviewToken.id == UUID(doomed)))
            await db.commit()
        browser.find(marker="revoke-tokens").click()
        await _rows_once(browser, lambda rows: doomed not in rows)
        await _unticked(browser, "review-tokens")
        await browser.should_not_see("Revoke this review token?")


@pytest.mark.asyncio
async def test_a_demoted_admin_opens_no_revoke_dialog(
    admin_world: AdminWorld, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_review_tokens_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        tick(browser, "review-tokens", _rows(browser)[admin_world.doomed_review_token])
        await _demote(test_engine, admin_world.admin)
        browser.find(marker="revoke-tokens").click()
        await browser.should_see("Your admin session is no longer valid", retries=50)
        await browser.should_not_see("Revoke this review token?")


@dataclass(frozen=True)
class _Orphans:
    first: UUID
    second: UUID
    owned: UUID


@pytest_asyncio.fixture
async def orphans(admin_world: AdminWorld, test_engine: AsyncEngine) -> AsyncIterator[_Orphans]:
    """Two orphaned jobs and one the admin owns."""
    jobs = [
        Job(owner_id=None, research_question="First orphan?", status="completed"),
        Job(owner_id=None, research_question="Second orphan?", status="completed"),
        Job(owner_id=admin_world.admin, research_question="Owned already?", status="completed"),
    ]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(jobs)
        await db.commit()
    yield _Orphans(*(job.id for job in jobs))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        await db.commit()


async def _owners(test_engine: AsyncEngine, orphans: _Orphans) -> list[str | None]:
    """The owner of each job of ``orphans``, in order."""
    async with AsyncSession(test_engine) as db:
        jobs = [
            await db.get_one(Job, job_id)
            for job_id in (orphans.first, orphans.second, orphans.owned)
        ]
    return [None if job.owner_id is None else str(job.owner_id) for job in jobs]


def _orphan_rows(browser: SimulatedBrowser) -> dict[str, dict[str, Any]]:
    [table] = browser.find(kind=ui.table, marker="orphaned-jobs").elements
    return {row["full_id"]: row for row in table.rows}


async def _pick_user(browser: SimulatedBrowser, user_id: str) -> None:
    """Tick ``user_id`` in the open assign dialog."""
    await browser.should_see(kind=ui.table, marker="assignees", retries=50)
    browser.find(kind=ui.input, marker="assignees-search").type("@tables.test")
    [users] = browser.find(kind=ui.table, marker="assignees").elements
    deadline = time.monotonic() + 5
    while user_id not in (found := {row["id"]: row for row in users.rows}):
        assert time.monotonic() < deadline, f"never listed: {users.rows}"
        await asyncio.sleep(0.02)
    tick(browser, "assignees", found[user_id])


@pytest.mark.asyncio
async def test_ticked_orphaned_jobs_go_to_one_user_and_the_one_taken_meanwhile_is_named(
    admin_world: AdminWorld, orphans: _Orphans, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_orphaned_jobs_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, marker="orphaned-jobs", retries=50)
        rows = _orphan_rows(browser)
        assert str(orphans.owned) not in rows
        tick(
            browser,
            "orphaned-jobs",
            rows[str(orphans.first)],
            rows[str(orphans.second)],
            {"full_id": str(orphans.owned), "title": "Owned already?"},
            {"full_id": "no-id", "title": "Forged"},
        )
        browser.find(marker="assign-jobs").click()
        await browser.should_see("Assign these 2 jobs to one user.", retries=50)
        await browser.should_see(kind=ui.item_label, content="First orphan?")
        await browser.should_not_see(kind=ui.item_label, content="Owned already?")
        assert not _enabled(browser, "confirm-assign")
        await _pick_user(browser, admin_world.kept_user)
        assert _enabled(browser, "confirm-assign")
        async with AsyncSession(test_engine) as db:
            await db.execute(
                update(Job).where(Job.id == orphans.second).values(owner_id=admin_world.admin)
            )
            await db.commit()
        browser.find(marker="confirm-assign").click()
        await browser.should_see(
            'Assigned 1 job to Kept. Could not assign "Second orphan?"', retries=50
        )
        await _unticked_orphans(browser)
    admin = str(admin_world.admin)
    assert await _owners(test_engine, orphans) == [admin_world.kept_user, admin, admin]


async def _unticked_orphans(browser: SimulatedBrowser) -> None:
    """Wait until the table, hidden once it has no rows, holds no tick and no assigned job."""
    assert browser.client is not None
    [table] = [
        element
        for element in browser.client.layout.descendants()
        if isinstance(element, ui.table) and "orphaned-jobs" in element._markers
    ]
    deadline = time.monotonic() + 5
    while table.selected or any("orphan?" in row["title"] for row in table.rows):
        assert time.monotonic() < deadline, f"still listed: {table.rows}"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_assigning_jobs_that_all_found_an_owner_meanwhile_opens_no_dialog(
    admin_world: AdminWorld, orphans: _Orphans, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_orphaned_jobs_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, marker="orphaned-jobs", retries=50)
        rows = _orphan_rows(browser)
        tick(browser, "orphaned-jobs", rows[str(orphans.first)], rows[str(orphans.second)])
        async with AsyncSession(test_engine) as db:
            await db.execute(
                update(Job).where(Job.owner_id.is_(None)).values(owner_id=admin_world.admin)
            )
            await db.commit()
        browser.find(marker="assign-jobs").click()
        await _unticked_orphans(browser)
        await browser.should_not_see(marker="confirm-assign")


@pytest.mark.asyncio
async def test_a_demoted_admin_opens_no_assign_dialog(
    admin_world: AdminWorld, orphans: _Orphans, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_orphaned_jobs_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, marker="orphaned-jobs", retries=50)
        tick(browser, "orphaned-jobs", _orphan_rows(browser)[str(orphans.first)])
        await _demote(test_engine, admin_world.admin)
        browser.find(marker="assign-jobs").click()
        await browser.should_see("Your admin session is no longer valid", retries=50)
        await browser.should_not_see(marker="confirm-assign")
