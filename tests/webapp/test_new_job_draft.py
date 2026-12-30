"""The New job form keeps its draft in the browser tab."""

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as Browser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, Session, User
from openscientist.exceptions import BudgetExceededError
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.pages import new_job
from openscientist.webapp_components.utils import job_draft
from tests.db_outage import Forwarder

QUESTION = "Why do corals bleach when the water warms?"


@pytest_asyncio.fixture
async def signed_in(
    test_engine: AsyncEngine, database: Forwarder
) -> AsyncIterator[tuple[str, str]]:
    """The id and session token of an approved user."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"draft-{uuid4().hex}@page.test", name="Drafter", is_approved=True)
        db.add(user)
        await db.flush()
        login, token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield str(user.id), token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id == user.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> JobManager:
    from openscientist import web_app

    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    return manager


class _Tab:
    """The sessionStorage of a browser tab, as far as the draft uses it."""

    def __init__(self, browser: Browser, draft: dict[str, object] | None) -> None:
        self.draft = draft
        self.reads = 0
        browser.javascript_rules[re.compile(r".*sessionStorage\.getItem", re.S)] = self._read
        self._simulate = browser._simulate_javascript
        browser._simulate_javascript = self._run  # type: ignore[method-assign]

    def _read(self, _: re.Match[str]) -> dict[str, object] | None:
        self.reads += 1
        return self.draft

    def _run(self, code: str) -> None:
        if "sessionStorage.removeItem" in code:
            self.draft = None
        self._simulate(code)


# user_simulation unloads the module of its root, so the roots live in this one.
async def _new_job() -> None:
    await new_job.new_job_page()


def _navigator() -> None:
    render_navigator()


def _draft(user_id: str, **values: object) -> dict[str, object]:
    return {"user": user_id, "values": {"question": QUESTION, **values}}


async def _until(condition: Callable[[], object]) -> None:
    for _ in range(50):
        if condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the page did not get there within 5 s")


def _values(browser: Browser) -> tuple[str | None, float | None, bool | None, bool | None]:
    [question] = browser.find(ui.textarea).elements
    [iterations] = browser.find(ui.number).elements
    [hypotheses] = browser.find(kind=ui.switch, content="Hypothesis Generation").elements
    [coinvestigate] = browser.find(kind=ui.switch, content="Coinvestigate Mode").elements
    return question.value, iterations.value, hypotheses.value, coinvestigate.value


async def _open_form(browser: Browser, token: str) -> None:
    browser.http_client.cookies.set("session_token", token)
    await browser.open("/")
    await browser.should_see("Start Discovery", retries=50)


async def test_the_form_opens_with_the_draft_of_its_tab(
    signed_in: tuple[str, str], manager: JobManager
) -> None:
    user_id, token = signed_in
    async with user_simulation(root=_new_job) as browser:
        _Tab(browser, _draft(user_id, iterations="6", hypotheses=True, coinvestigate=True))
        await _open_form(browser, token)
        await _until(lambda: _values(browser)[0])
        assert _values(browser) == (QUESTION, 6, True, True)


@pytest.mark.parametrize(
    ("typed", "restored", "error"),
    [("", 10, None), ("1", 1, "At least 2"), ("900", 900, "At most 20")],
)
async def test_restored_iterations_show_their_error(
    signed_in: tuple[str, str], manager: JobManager, typed: str, restored: int, error: str | None
) -> None:
    user_id, token = signed_in
    async with user_simulation(root=_new_job) as browser:
        _Tab(browser, _draft(user_id, iterations=typed))
        await _open_form(browser, token)
        await _until(lambda: _values(browser)[0])
        assert _values(browser)[1] == restored
        [iterations] = browser.find(ui.number).elements
        assert iterations.error == error


async def test_the_draft_of_another_user_is_not_shown(
    signed_in: tuple[str, str], manager: JobManager
) -> None:
    _, token = signed_in
    async with user_simulation(root=_new_job) as browser:
        tab = _Tab(browser, _draft(str(uuid4()), iterations="6", hypotheses=True))
        await _open_form(browser, token)
        await _until(lambda: tab.reads)
        await asyncio.sleep(0.2)
        assert _values(browser) == ("", 10, False, False)


async def test_a_browser_that_does_not_answer_gets_the_empty_form(
    signed_in: tuple[str, str],
    manager: JobManager,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(job_draft, "_READ_TIMEOUT", 0.1)
    _, token = signed_in
    async with user_simulation(root=_new_job) as browser:
        await _open_form(browser, token)
        await asyncio.sleep(0.5)
        assert _values(browser) == ("", 10, False, False)
    assert "JavaScript did not respond" not in caplog.text


async def test_starting_the_job_clears_the_draft(
    signed_in: tuple[str, str], manager: JobManager, test_engine: AsyncEngine
) -> None:
    user_id, token = signed_in
    async with user_simulation(root=_new_job) as browser:
        tab = _Tab(browser, _draft(user_id))
        await _open_form(browser, token)
        await _until(lambda: _values(browser)[0])
        browser.find(kind=ui.button, content="Start Discovery").click()
        await _until(lambda: tab.draft is None)
    async with AsyncSession(test_engine) as db:
        [job] = (await db.execute(select(Job).where(Job.owner_id == user_id))).scalars()
    assert job.research_question == QUESTION


async def test_a_refused_start_keeps_the_draft(
    signed_in: tuple[str, str], manager: JobManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(**_: object) -> None:
        raise BudgetExceededError("Project monthly spend limit reached.")

    monkeypatch.setattr(manager, "create_job", refuse)
    user_id, token = signed_in
    async with user_simulation(root=_new_job) as browser:
        tab = _Tab(browser, _draft(user_id))
        await _open_form(browser, token)
        await _until(lambda: _values(browser)[0])
        browser.find(kind=ui.button, content="Start Discovery").click()
        await _until(lambda: browser.notify.messages)
        await asyncio.sleep(0.2)
        assert tab.draft == _draft(user_id)
        assert _values(browser)[0] == QUESTION


async def test_signing_out_clears_the_draft() -> None:
    async with user_simulation(root=_navigator) as browser:
        tab = _Tab(browser, _draft(str(uuid4())))
        await browser.open("/")
        browser.find("Logout").click()
        await _until(lambda: tab.draft is None)
