"""The open tab and the search text of the job, admin and jobs pages, kept in
the address across reloads, Back and shared links."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as Browser
from nicegui.testing import user_simulation
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Administrator, Job, JobShare, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.admin import admin_page
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from tests.db_outage import Forwarder

_REPLACED_ADDRESS = re.compile(r'history\.replaceState\(\{\}, "", ("(?:[^"\\]|\\.)*")\)')

_AWKWARD_SEARCH = '50% a&b=c #1 +é "q" </script>\''


@dataclass(frozen=True)
class _Visitor:
    token: str
    completed: str
    running: str
    awkward: str
    shared: str


@pytest_asyncio.fixture
async def visitor(
    database: Forwarder,
    test_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Visitor]:
    """An administrator with a live session, three jobs and one shared by someone else."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user, sharer = (
            User(email=f"{name}-{uuid4().hex}@address.test", name=name, is_approved=True)
            for name in ("Visitor", "Sharer")
        )
        db.add_all([user, sharer])
        await db.flush()
        completed, running, awkward, shared = jobs = [
            Job(owner_id=owner.id, research_question=question, status=status)
            for owner, question, status in (
                (user, "Completed question", "completed"),
                (user, "Running question", "running"),
                (user, f"Why {_AWKWARD_SEARCH} matters", "completed"),
                (sharer, "Shared question", "completed"),
            )
        ]
        login, token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([*jobs, login, Administrator(user_id=user.id)])
        await db.flush()
        db.add(JobShare(job_id=shared.id, shared_with_user_id=user.id, permission_level="view"))
        await db.commit()
    for job in jobs:
        (tmp_path / str(job.id)).mkdir()
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    yield _Visitor(token, *(str(job.id) for job in (completed, running, awkward, shared)))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        await db.execute(delete(User).where(User.id.in_([user.id, sharer.id])))
        await db.commit()


# The simulation unloads the module of every page function defined outside the
# tests, so the pages are registered through functions of this one.
async def _job(job_id: str) -> object:
    return await job_detail_page(job_id)


async def _admin() -> object:
    return await admin_page()


async def _jobs() -> object:
    return await jobs_page()


@asynccontextmanager
async def _browsing(token: str) -> AsyncIterator[Browser]:
    """A browser on the real pages whose history entry follows ``replaceState``,
    which NiceGUI's simulated browser ignores."""
    async with user_simulation() as browser:
        ui.page("/job/{job_id}")(_job)
        ui.page("/admin")(_admin)
        ui.page("/jobs")(_jobs)
        browser.http_client.cookies.set("session_token", token)
        simulate = browser._simulate_javascript

        def follow_replacements(code: str) -> None:
            if match := _REPLACED_ADDRESS.search(code):
                browser.back_history[-1] = json.loads(match.group(1))
            simulate(code)

        browser._simulate_javascript = follow_replacements  # type: ignore[method-assign]
        yield browser


def _elements[T: ui.element](browser: Browser, kind: type[T]) -> list[T]:
    assert browser.client is not None
    return [element for element in browser.client.elements.values() if isinstance(element, kind)]


def _open_tab(browser: Browser) -> object:
    [tabs] = _elements(browser, ui.tabs)
    return tabs.value.props["name"] if isinstance(tabs.value, ui.tab) else tabs.value


def _query(browser: Browser) -> dict[str, list[str]]:
    return parse_qs(urlsplit(browser.back_history[-1]).query)


async def _eventually(condition: Callable[[], bool]) -> None:
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the page never reached the expected state")


async def _reload(browser: Browser) -> None:
    left = browser.client
    browser.navigate.reload()
    await _eventually(lambda: browser.client is not left)


async def _choose(browser: Browser, tab: str) -> None:
    address = browser.back_history[-1]
    browser.find(kind=ui.tab, content=tab).click()
    await _eventually(lambda: browser.back_history[-1] != address)


def _search_box(browser: Browser, marker: str) -> ui.input:
    return next(box for box in _elements(browser, ui.input) if marker in box._markers)


def _listed(browser: Browser, marker: str) -> set[str]:
    [table] = [table for table in _elements(browser, ui.table) if marker in table._markers]
    return {row["job_id"] for row in table.rows}


@pytest.mark.asyncio
async def test_a_reloaded_job_page_stays_on_its_open_tab(visitor: _Visitor) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open(f"/job/{visitor.completed}")
        assert _open_tab(browser) == "Research Log"
        await _choose(browser, "Chat")
        await _reload(browser)
        assert _open_tab(browser) == "Chat"
        assert len(browser.back_history) == 1
        await _choose(browser, "Research Log")
        assert browser.back_history == [f"/job/{visitor.completed}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", ["Report", "Nonsense", "", "research log"])
async def test_a_tab_a_job_cannot_open_falls_back_to_the_log(visitor: _Visitor, tab: str) -> None:
    """The address then names the open tab, so the reload once the job ends stays on it."""
    async with _browsing(visitor.token) as browser:
        await browser.open(f"/job/{visitor.running}?tab={quote(tab)}")
        assert _open_tab(browser) == "Research Log"
        assert "tab" not in _query(browser)


@pytest.mark.asyncio
@pytest.mark.parametrize("html", [True, False])
async def test_a_link_to_a_report_loads_it(visitor: _Visitor, tmp_path: Path, html: bool) -> None:
    job_dir = tmp_path / visitor.completed
    (job_dir / "final_report.md").write_text("The written conclusion")
    if html:
        (job_dir / "final_report.html").write_text("<html></html>")
    async with _browsing(visitor.token) as browser:
        await browser.open(f"/job/{visitor.completed}?tab=Report")
        assert _open_tab(browser) == "Report"
        if html:
            source = f"/web/jobs/{visitor.completed}/report.html"
            assert source in {
                element.props.get("src") for element in _elements(browser, ui.element)
            }
        else:
            await browser.should_see("The written conclusion", retries=50)


@pytest.mark.asyncio
async def test_the_reload_on_a_status_change_stays_on_the_open_tab(
    visitor: _Visitor, test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open(f"/job/{visitor.running}?from=mail")
        left = browser.client
        async with AsyncSession(test_engine) as db:
            await db.execute(
                update(Job).where(Job.id == visitor.running).values(status="completed")
            )
            await db.commit()
        await _eventually(lambda: browser.client is not left)
        assert browser.back_history == [f"/job/{visitor.running}?from=mail"]


@pytest.mark.asyncio
async def test_a_reloaded_admin_page_stays_on_its_open_tab(visitor: _Visitor) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open("/admin?tab=Users")
        await _choose(browser, "Review Tokens")
        await _reload(browser)
        assert _open_tab(browser) == "Review Tokens"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "tab"),
    [("/admin", "Users"), ("/admin?tab=Settings", "Settings"), ("/admin?tab=Nonsense", "Users")],
)
async def test_an_admin_link_opens_its_tab(visitor: _Visitor, address: str, tab: str) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open(address)
        assert _open_tab(browser) == tab


@pytest.mark.asyncio
async def test_back_returns_to_the_jobs_search(visitor: _Visitor) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open("/jobs")
        await _eventually(lambda: len(_listed(browser, "owned-jobs")) == 3)
        browser.find(marker="owned-jobs-search").type(_AWKWARD_SEARCH)
        await _eventually(lambda: _listed(browser, "owned-jobs") == {visitor.awkward})

        await browser.open(f"/job/{visitor.awkward}")
        left = browser.client
        browser.navigate.back()
        await _eventually(lambda: browser.client is not left)

        await _eventually(lambda: _listed(browser, "owned-jobs") == {visitor.awkward})
        box = _search_box(browser, "owned-jobs-search")
        assert box.value == _AWKWARD_SEARCH
        assert box.visible

        browser.find(marker="owned-jobs-search").clear()
        await _eventually(lambda: len(_listed(browser, "owned-jobs")) == 3)
        assert browser.back_history == ["/jobs"]


@pytest.mark.asyncio
async def test_each_jobs_tab_keeps_its_own_search(visitor: _Visitor) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open("/jobs")
        await _eventually(lambda: len(_listed(browser, "owned-jobs")) == 3)
        browser.find(marker="owned-jobs-search").type("completed")
        await _choose(browser, "Shared with me")
        await browser.should_see(marker="shared-jobs-search", retries=50)
        browser.find(marker="shared-jobs-search").type("nothing like this")
        await _eventually(lambda: "shared_search" in _query(browser))
        await _reload(browser)
        assert _open_tab(browser) == "Shared with me"
        assert _search_box(browser, "owned-jobs-search").value == "completed"
        assert _search_box(browser, "shared-jobs-search").value == "nothing like this"
        await _eventually(lambda: _search_box(browser, "shared-jobs-search").visible)
        assert _listed(browser, "shared-jobs") == set()


@pytest.mark.asyncio
async def test_a_null_character_in_the_address_does_not_break_the_search(
    visitor: _Visitor,
) -> None:
    """PostgreSQL refuses text holding one."""
    async with _browsing(visitor.token) as browser:
        await browser.open("/jobs?search=Running%00")
        await _eventually(lambda: _listed(browser, "owned-jobs") == {visitor.running})


@pytest.mark.asyncio
async def test_a_search_too_long_for_an_address_still_searches(visitor: _Visitor) -> None:
    async with _browsing(visitor.token) as browser:
        await browser.open("/jobs?search=Running")
        await _eventually(lambda: _listed(browser, "owned-jobs") == {visitor.running})
        browser.find(marker="owned-jobs-search").type("x" * 5000)
        await _eventually(lambda: _listed(browser, "owned-jobs") == set())
        assert browser.back_history == ["/jobs"]
