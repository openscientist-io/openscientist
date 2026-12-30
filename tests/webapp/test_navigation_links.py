"""The navigation offers every page as a link and marks the current one."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from nicegui.testing.user_interaction import UserInteraction
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.common import OPENSCIENTIST_DOCS_URL
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.skills_list import skills_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage


def _navigations(client: Client) -> list[list[ui.button]]:
    """The entries of each labelled ``nav`` element on the page."""
    return [
        [entry for entry in element.descendants() if isinstance(entry, ui.button)]
        for element in client.elements.values()
        if element.tag == "nav" and element.props.get("aria-label")
    ]


@pytest_asyncio.fixture
async def job_owner(
    database: Forwarder,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[tuple[str, str]]:
    """The session token of an approved user and the id of their job."""
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"{uuid4().hex}@navigation.test", name="Owner", is_approved=True)
        db.add(owner)
        await db.flush()
        job = Job(owner_id=owner.id, research_question="Where am I?", status="completed")
        login, token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([job, login])
        await db.commit()
    yield token, str(job.id)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id == owner.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "current"),
    [
        ("jobs", "/jobs"),
        ("job", "/jobs"),
        ("missing job", "/jobs"),
        ("skills", "/skills"),
    ],
)
async def test_each_page_marks_its_own_entry(
    page: str, current: str, job_owner: tuple[str, str], served_page: ServedPage
) -> None:
    token, job_id = job_owner
    pages: dict[str, Callable[[], Awaitable[None]]] = {
        "jobs": jobs_page,
        "job": lambda: job_detail_page(job_id),
        "missing job": lambda: job_detail_page(str(uuid4())),
        "skills": skills_page,
    }
    client, _ = await served_page(token, pages[page], lambda client: None)
    navigations = _navigations(client)
    assert len(navigations) == 2
    for entries in navigations:
        assert entries[0].text == "Jobs"
        assert [e.props["href"] for e in entries if e.props.get("aria-current") == "page"] == [
            current
        ]


@pytest.mark.asyncio
async def test_every_entry_but_logout_is_a_link() -> None:
    async with user_simulation(root=render_navigator) as browser:
        await browser.open("/")
        assert browser.client is not None
        navigations = _navigations(browser.client)
    assert len(navigations) == 2
    for entries in navigations:
        assert [(e.text, e.props.get("href"), e.props.get("target")) for e in entries] == [
            ("Jobs", "/jobs", None),
            ("Skills", "/skills", None),
            ("Datasets", "/datasets", None),
            ("API Keys", "/api-keys", None),
            ("Settings", "/settings", None),
            ("Docs", OPENSCIENTIST_DOCS_URL, "_blank"),
            ("Logout", None, None),
        ]


@pytest.mark.asyncio
async def test_the_phone_menu_closes_when_an_entry_is_used() -> None:
    async with user_simulation(root=render_navigator) as browser:
        await browser.open("/")
        (drawer,) = browser.find(ui.right_drawer).elements
        # The drawer stays on this page when Docs opens in another tab.
        (docs,) = [
            entry
            for entry in drawer.descendants()
            if isinstance(entry, ui.button) and entry.props.get("href") == OPENSCIENTIST_DOCS_URL
        ]
        drawer.show()
        UserInteraction(browser, {docs}, None).click()
        assert drawer.value is False
