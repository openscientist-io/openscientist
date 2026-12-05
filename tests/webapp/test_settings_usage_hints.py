"""The settings hints, drawn from committed usage rows."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui.testing import user_simulation
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.admin import usage_hints
from openscientist.database.models import Job, User
from openscientist.webapp_components.pages.settings_panel import render_settings_panel


@pytest_asyncio.fixture
async def waiting_users(test_engine: AsyncEngine) -> AsyncIterator[None]:
    """Two users whose jobs each waited 2h40m behind the one slot in the last
    day, in a chain of 2h40m jobs each submitted as the one before it started."""
    now = datetime.now(UTC)
    async with AsyncSession(test_engine) as db:
        owners = [User(email=f"wait-{uuid4().hex}@usage.test", name="Waiter") for _ in range(3)]
        db.add_all(owners)
        await db.flush()
        ids = [owner.id for owner in owners]
        for index, owner in enumerate(owners):
            started = now - timedelta(hours=16) + index * timedelta(minutes=160)
            db.add(
                Job(
                    owner_id=owner.id,
                    research_question="Waited",
                    status="completed",
                    created_at=started - timedelta(minutes=160 if index else 0),
                    started_at=started,
                    ended_at=started + timedelta(minutes=160),
                )
            )
        await db.commit()
    yield
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id.in_(ids)))
        await db.execute(delete(User).where(User.id.in_(ids)))
        await db.commit()


async def test_a_hint_shows_under_max_concurrent_jobs(
    admin_token: str, waiting_users: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage_hints, "available_memory_mib", lambda: 64 * 1024)
    async with user_simulation(root=render_settings_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see("2 users waited a median of 2h40m", retries=50)
        await browser.should_see("Raise it to 2")


async def test_no_hint_shows_without_a_signal(admin_token: str) -> None:
    async with user_simulation(root=render_settings_panel) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see("Max concurrent jobs", retries=50)
        await browser.should_not_see("waited a median")
