"""The Pending Approval tab lists the waiting accounts, the longest waiting
first, and approves the ticked ones on the admin's own session."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Session, User
from openscientist.webapp_components.pages.admin import render_pending_panel
from tests.db_outage import Forwarder


@dataclass(frozen=True)
class PendingWorld:
    """A signed-in admin and three accounts pending for five days, two days and an hour."""

    token: str
    tag: str
    admin: UUID
    oldest: str
    middle: str
    newest: str


@pytest_asyncio.fixture
async def pending_world(
    database: Forwarder, test_engine: AsyncEngine
) -> AsyncIterator[PendingWorld]:
    tag = uuid4().hex[:12]
    now = datetime.now(UTC)
    admin = User(email=f"admin@{tag}.test", name="Admin", is_approved=True)
    oldest, middle, newest = (
        User(email=f"{name}@{tag}.test", name=name.title(), created_at=now - age)
        for name, age in (
            ("oldest", timedelta(days=5)),
            ("middle", timedelta(days=2)),
            ("newest", timedelta(hours=1)),
        )
    )
    everyone = [admin, oldest, middle, newest]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(everyone)
        await db.flush()
        login, token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([Administrator(user_id=admin.id), login])
        await db.commit()
    yield PendingWorld(token, tag, admin.id, str(oldest.id), str(middle.id), str(newest.id))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([u.id for u in everyone])))
        await db.commit()


def _row_ids(browser: SimulatedBrowser) -> list[str]:
    return [str(row["id"]) for table in browser.find(ui.table).elements for row in table.rows]


async def _rows_once(browser: SimulatedBrowser, expected: list[str]) -> None:
    """Wait for the table to show exactly ``expected``, as searches and
    reloads update it in place."""
    deadline = time.monotonic() + 5
    while _row_ids(browser) != expected:
        assert time.monotonic() < deadline, f"the table shows {_row_ids(browser)}"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_ticked_accounts_are_approved_by_the_admin(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=render_pending_panel) as browser:
        browser.http_client.cookies.set("session_token", world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        await browser.should_see("waiting for approval, the longest for")
        browser.find(kind=ui.input).type(world.tag)
        await _rows_once(browser, [world.oldest, world.middle, world.newest])

        table = browser.find(ui.table).elements.pop()
        table.selected = [row for row in table.rows if row["id"] != world.newest]
        browser.find(kind=ui.button, content="Approve ticked").click()
        await browser.should_see("Approved 2 accounts", retries=50)
        await _rows_once(browser, [world.newest])

    async with AsyncSession(test_engine) as db:
        approvals = dict(
            (
                await db.execute(
                    select(User.id, User.approved_by).where(
                        User.id.in_([UUID(world.oldest), UUID(world.middle), UUID(world.newest)])
                    )
                )
            )
            .tuples()
            .all()
        )
    assert approvals == {
        UUID(world.oldest): world.admin,
        UUID(world.middle): world.admin,
        UUID(world.newest): None,
    }
