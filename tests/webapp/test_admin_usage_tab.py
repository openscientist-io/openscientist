"""The Usage tab draws every histogram, keeps them current, and downloads them."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as Browser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Job, Session, User
from openscientist.database.models.session import hash_session_token
from openscientist.webapp_components.pages import usage_panel
from openscientist.webapp_components.pages.admin import admin_page
from openscientist.webapp_components.pages.usage_panel import render_usage_panel

_TITLES = {
    "Queue wait per user",
    "Slot occupancy",
    "Run duration by outcome",
    "Cost per job",
    "Iterations reached",
    "Cancel delay before start",
    "LLM latency",
    "Executor run time",
}


@pytest_asyncio.fixture
async def jobs_of(
    test_engine: AsyncEngine,
) -> AsyncIterator[Callable[[int], Awaitable[str]]]:
    """Commits a finished job for a new user and returns their email, and
    deletes them all afterwards."""
    owners: list[UUID] = []

    async def add(waited_minutes: int) -> str:
        now = datetime.now(UTC)
        async with AsyncSession(test_engine) as db:
            email = f"usage-{uuid4().hex}@usage.test"
            owner = User(email=email, name="Usage")
            db.add(owner)
            await db.flush()
            owners.append(owner.id)
            created = now - timedelta(hours=3)
            started = created + timedelta(minutes=waited_minutes)
            db.add(
                Job(
                    owner_id=owner.id,
                    research_question="Usage",
                    status="completed",
                    created_at=created,
                    started_at=started,
                    ended_at=started + timedelta(minutes=10),
                )
            )
            await db.commit()
        return email

    yield add
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id.in_(owners)))
        await db.execute(delete(User).where(User.id.in_(owners)))
        await db.commit()


async def _open_usage_tab(browser: Browser, token: str) -> list[ui.echart]:
    browser.http_client.cookies.set("session_token", token)
    await browser.open("/")
    browser.find(kind=ui.tab, content="Usage").click()
    await browser.should_see("the scheduler window", retries=100)
    return list(browser.find(kind=ui.echart).elements)


def _chart(charts: list[ui.echart], key: str) -> ui.echart:
    return next(chart for chart in charts if chart.props["data-histogram"] == key)


async def test_the_usage_tab_draws_every_histogram(admin_token: str) -> None:
    async with user_simulation(root=admin_page) as browser:
        charts = await _open_usage_tab(browser, admin_token)

        assert {chart.options["title"]["text"] for chart in charts} == _TITLES
        for chart in charts:
            assert "saveAsImage" in chart.options["toolbox"]["feature"]


async def test_download_all_hands_every_chart_to_the_browser(
    admin_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts: list[str] = []
    monkeypatch.setattr(ui, "run_javascript", lambda code, **_: scripts.append(code))
    async with user_simulation(root=admin_page) as browser:
        charts = await _open_usage_tab(browser, admin_token)
        browser.find(kind=ui.button, content="Download all").click()

    [script] = [script for script in scripts if "getElement" in script]
    ids = re.search(r"\n\((\[[\d, ]*\]), ", script)
    assert ids is not None
    assert sorted(json.loads(ids.group(1))) == sorted(chart.id for chart in charts)
    assert re.search(r'"openscientist-usage-\d{8}-\d{4}\.png"\)$', script.strip())


async def test_charts_follow_new_jobs_while_the_tab_is_open(
    admin_token: str,
    jobs_of: Callable[[int], Awaitable[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage_panel, "REFRESH_SECONDS", 0.1)
    async with user_simulation(root=admin_page) as browser:
        charts = await _open_usage_tab(browser, admin_token)
        wait = _chart(charts, "queue_wait")
        email = await jobs_of(160)

        def owners() -> list[str]:
            return [series["name"] for series in wait.options["series"]]

        for _ in range(100):
            if email in owners():
                break
            await asyncio.sleep(0.05)

        assert email in owners()
        assert _chart(list(browser.find(kind=ui.echart).elements), "queue_wait") is wait


async def test_an_unreadable_window_says_so(
    admin_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: object, **__: object) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(usage_panel, "load_usage", fail)
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        browser.find(kind=ui.tab, content="Usage").click()
        await browser.should_see("The usage could not be read. Check server logs.", retries=100)

        assert not browser.find(kind=ui.button, content="Download all").elements.pop().enabled


async def test_a_demoted_admin_stops_the_refresh(
    admin_token: str, test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Distinct from the 0.1 s timers that render the admin tabs.
    monkeypatch.setattr(usage_panel, "REFRESH_SECONDS", 0.15)
    async with user_simulation(root=admin_page) as browser:
        await _open_usage_tab(browser, admin_token)
        [timer] = [
            timer
            for timer in browser.find(kind=ui.timer).elements
            if timer.interval == usage_panel.REFRESH_SECONDS
        ]
        async with AsyncSession(test_engine) as db:
            admin_id = await db.scalar(
                select(Session.user_id).where(Session.token_hash == hash_session_token(admin_token))
            )
            await db.execute(delete(Administrator).where(Administrator.user_id == admin_id))
            await db.commit()
        for _ in range(100):
            if not timer.active:
                break
            await asyncio.sleep(0.05)

        assert not timer.active


async def test_a_non_admin_sees_no_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_admin() -> None:
        return None

    monkeypatch.setattr(usage_panel, "admin_access", no_admin)

    async def page() -> None:
        await render_usage_panel("nobody")
        ui.label("rendered")

    async with user_simulation(root=page) as browser:
        await browser.open("/")
        await browser.should_see("rendered")
        await browser.should_not_see("Download all")
