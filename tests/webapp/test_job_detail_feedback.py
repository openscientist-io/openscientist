"""The feedback panel of a job page in a signed-in NiceGUI client.

A job in ``awaiting_feedback`` offers Submit & Continue and Continue Without
Feedback, both bound to one handler. Two clicks racing on the event loop must
store the feedback once and resume the job once, and a failed save must leave
the buttons usable.

The page is built the way NiceGUI serves it (see ``served_page``).
"""

from __future__ import annotations

import gc
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import FeedbackHistory, Job, Session, User
from openscientist.job.types import JobStatus
from openscientist.job_manager import JobManager
from openscientist.knowledge_state import KnowledgeState
from openscientist.webapp_components.pages.job_detail import feedback, job_detail_page
from openscientist.webapp_components.utils.permissions import JobAccess
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage, fire_click_twice, fire_clicks

FEEDBACK = "focus on the pathway"


@pytest_asyncio.fixture
async def feedback_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """An owner with a live session and a job paused after its second
    iteration, committed in ``awaiting_feedback``."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"owner-{uuid4().hex}@feedback.test", name="Owner", is_approved=True)
        db.add(owner)
        await db.flush()
        job = Job(
            owner_id=owner.id,
            research_question="Feedback question",
            status="awaiting_feedback",
            current_iteration=2,
            max_iterations=5,
        )
        db.add(job)
        await db.flush()
        login, login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield {
        "job_id": str(job.id),
        "token": login_token,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(FeedbackHistory).where(FeedbackHistory.job_id == job.id))
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The page reads the job directory and the latest job from the job manager."""
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))


async def _served(served_page: ServedPage, job: dict[str, str]) -> Client:
    client, _sent = await served_page(
        job["token"],
        lambda: job_detail_page(job["job_id"]),
        lambda _client: None,
    )
    return client


async def test_progress_opens_on_the_decision_and_returns_to_it_after_reload(
    database: Forwarder, feedback_job: dict[str, str]
) -> None:
    async def page() -> None:
        await job_detail_page(feedback_job["job_id"])

    async with user_simulation(root=page) as browser:
        browser.http_client.cookies.set("session_token", feedback_job["token"])
        await browser.open("/")
        await browser.should_see("Feedback question")
        await browser.should_see("1 iteration complete")
        await browser.should_see("Paused for feedback.")
        await browser.should_see("15 minutes")
        await browser.should_see("Last updated")
        await browser.should_see("Submit & Continue")
        await browser.should_not_see("Investigation Timeline")
        browser.find("Research Log").click()
        await browser.should_see("Investigation Timeline")
        await browser.open("/")
        await browser.should_see("Continue Without Feedback")
        await browser.should_not_see("2 iterations complete")


async def test_a_direct_log_link_opens_the_timeline_with_progress_one_click_away(
    database: Forwarder, feedback_job: dict[str, str]
) -> None:
    async def page() -> None:
        await job_detail_page(feedback_job["job_id"], tab="log")

    async with user_simulation(root=page) as browser:
        browser.http_client.cookies.set("session_token", feedback_job["token"])
        await browser.open("/")
        await browser.should_see("Investigation Timeline")
        await browser.should_not_see("Submit & Continue")
        browser.find("Progress").click()
        await browser.should_see("Submit & Continue")


async def test_reconnecting_at_a_later_pause_reloads_the_feedback_form(
    database: Forwarder,
    feedback_job: dict[str, str],
    test_engine: AsyncEngine,
    served_page: ServedPage,
) -> None:
    client = await _served(served_page, feedback_job)
    timer = next(e for e in client.elements.values() if isinstance(e, ui.timer) and e.interval == 2)
    async with AsyncSession(test_engine) as db:
        job = await db.get(Job, UUID(feedback_job["job_id"]))
        assert job is not None
        job.current_iteration += 1
        await db.commit()
    assert timer.callback is not None
    with client:
        await timer.callback()
    assert not timer.active
    assert any(event == "open" for _, event, _ in client.outbox.messages)


def _button(client: Client, text: str) -> ui.button:
    with client:
        return next(
            e for e in client.elements.values() if isinstance(e, ui.button) and e.text == text
        )


def _feedback_input(client: Client) -> ui.textarea:
    with client:
        return next(
            e
            for e in client.elements.values()
            if isinstance(e, ui.textarea) and e.label == "Your Feedback (optional)"
        )


@pytest.mark.asyncio
async def test_a_double_click_submits_the_feedback_once(
    database: Forwarder,
    test_engine: AsyncEngine,
    feedback_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clicks racing on the event loop store one feedback row, resume the
    job once, and never warn that the job is no longer waiting."""
    job_id = UUID(feedback_job["job_id"])
    client = await _served(served_page, feedback_job)
    button = _button(client, "Submit & Continue")
    with client:
        _feedback_input(client).value = FEEDBACK

    await fire_click_twice(button, client, monkeypatch)

    async with AsyncSession(test_engine) as db:
        rows = (
            (await db.execute(select(FeedbackHistory).where(FeedbackHistory.job_id == job_id)))
            .scalars()
            .all()
        )
        status = (await db.execute(select(Job.status).where(Job.id == job_id))).scalar_one()
    assert len(rows) == 1, f"expected one feedback row, got {len(rows)}"
    assert rows[0].feedback_text == FEEDBACK
    assert status == JobStatus.RUNNING.value
    notifies = [data for _target, kind, data in client.outbox.messages if kind == "notify"]
    assert not any(
        data.get("message") == "This job is no longer waiting for feedback." for data in notifies
    )
    assert sum(1 for data in notifies if data.get("message") == "Continuing to next iteration") == 1


@pytest.mark.asyncio
async def test_a_failed_save_leaves_the_feedback_buttons_usable(
    database: Forwarder,
    test_engine: AsyncEngine,
    feedback_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A feedback save that fails re-enables both buttons, stores nothing,
    and leaves the job waiting for its feedback."""

    async def _fail_save(
        self: KnowledgeState, job_id: str, session: AsyncSession | None = None
    ) -> None:
        raise RuntimeError("simulated feedback save failure")

    monkeypatch.setattr(KnowledgeState, "save_to_database", _fail_save)

    job_id = UUID(feedback_job["job_id"])
    client = await _served(served_page, feedback_job)
    button = _button(client, "Submit & Continue")
    continue_button = _button(client, "Continue Without Feedback")
    with client:
        _feedback_input(client).value = FEEDBACK

    with pytest.raises(RuntimeError, match="simulated feedback save failure"):
        await fire_clicks(button, client, monkeypatch)

    assert button.enabled is True
    assert continue_button.enabled is True

    async with AsyncSession(test_engine) as db:
        stored = (
            await db.execute(
                select(func.count())
                .select_from(FeedbackHistory)
                .where(FeedbackHistory.job_id == job_id)
            )
        ).scalar_one()
        status = (await db.execute(select(Job.status).where(Job.id == job_id))).scalar_one()
    assert stored == 0
    assert status == JobStatus.AWAITING_FEEDBACK.value


@pytest.mark.asyncio
async def test_feedback_is_confirmed_although_the_page_redraws(
    database: Forwarder,
    test_engine: AsyncEngine,
    feedback_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job page's poll clears the page while the submit checks access,
    and the submit still resumes the job and confirms it."""
    job_id = UUID(feedback_job["job_id"])
    client = await _served(served_page, feedback_job)
    button = _button(client, "Submit & Continue")
    with client:
        _feedback_input(client).value = FEEDBACK
    real_access = feedback.current_job_access

    async def redrawn_access(job_id: str, expected_user_id: str) -> JobAccess | None:
        client.content.clear()
        gc.collect()
        return await real_access(job_id, expected_user_id)

    monkeypatch.setattr(feedback, "current_job_access", redrawn_access)

    await fire_clicks(button, client, monkeypatch)

    async with AsyncSession(test_engine) as db:
        status = (await db.execute(select(Job.status).where(Job.id == job_id))).scalar_one()
    assert status == JobStatus.RUNNING.value
    notifies = [data for _target, kind, data in client.outbox.messages if kind == "notify"]
    assert any(data.get("message") == "Continuing to next iteration" for data in notifies)
