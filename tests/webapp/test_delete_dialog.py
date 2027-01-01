"""The buttons above the jobs list delete and share the ticked jobs, only ever
the caller's own, whatever the browser says is ticked."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import app, ui
from nicegui.client import Client
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, JobShare, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.jobs_list import jobs_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import tick_timers

CANCEL_CHOICE = "Cancel without report"


@dataclass(frozen=True)
class DeleteWorld:
    """An owner with two ended jobs and two running ones, and a stranger whose
    job is shared with the owner, both signed in."""

    owner_token: str
    ended: str
    failed: str
    running: str
    waiting: str
    strangers: str


@pytest_asyncio.fixture
async def world(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[DeleteWorld]:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        stranger = User(
            email=f"stranger-{uuid4().hex}@delete.test", name="Stranger", is_approved=True
        )
        owner = User(email=f"owner-{uuid4().hex}@delete.test", name="Owner", is_approved=True)
        db.add_all([stranger, owner])
        await db.flush()
        now = datetime.now(UTC)
        ended, failed, running, waiting = (
            Job(
                owner_id=owner.id,
                research_question=question,
                status=status,
                created_at=now - timedelta(minutes=age),
            )
            for age, (question, status) in enumerate(
                [
                    ("Ended question", "completed"),
                    ("Failed question", "failed"),
                    ("Running question", "running"),
                    ("Waiting question", "awaiting_feedback"),
                ]
            )
        )
        strangers = Job(
            owner_id=stranger.id, research_question="Private research", status="completed"
        )
        login, token = Session.issue(user_id=owner.id, expires_at=now + timedelta(days=1))
        db.add_all([ended, failed, running, waiting, strangers, login])
        await db.flush()
        db.add(JobShare(job_id=strangers.id, shared_with_user_id=owner.id, permission_level="edit"))
        await db.commit()
    yield DeleteWorld(token, *(str(job.id) for job in (ended, failed, running, waiting, strangers)))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id.in_([stranger.id, owner.id])))
        await db.execute(delete(User).where(User.id.in_([stranger.id, owner.id])))
        await db.commit()


@pytest.fixture(autouse=True)
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> JobManager:
    job_manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(web_app._state, "job_manager", job_manager)
    return job_manager


async def _until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def _open(browser: SimulatedBrowser, world: DeleteWorld) -> Client:
    """The jobs page with its tables filled."""
    browser.http_client.cookies.set("session_token", world.owner_token)
    client = await browser.open("/")
    await tick_timers(client, 5.0)
    return client


def _table(browser: SimulatedBrowser) -> ui.table:
    return browser.find(kind=ui.table, marker="owned-jobs").elements.pop()


def _tick(browser: SimulatedBrowser, *job_ids: str) -> None:
    """Tick ``job_ids`` as the browser reports it, listed by the table or not."""
    browser.find(kind=ui.table, marker="owned-jobs").trigger(
        "selection",
        {
            "added": True,
            "rows": [{"job_id": job_id, "question": "Forged", "status": "x"} for job_id in job_ids],
            "keys": list(job_ids),
        },
    )


def _action(browser: SimulatedBrowser, marker: str) -> tuple[bool, str]:
    """Whether the button is enabled, and the count its badge shows."""
    button = browser.find(kind=ui.button, marker=marker).elements.pop()
    badge = next(e for e in button.descendants(include_self=False) if isinstance(e, ui.badge))
    return button.enabled, badge.text if badge.visible else ""


async def _left(test_engine: AsyncEngine, world: DeleteWorld) -> set[str]:
    async with AsyncSession(test_engine) as db:
        listed = [world.ended, world.failed, world.running, world.waiting, world.strangers]
        found = await db.scalars(select(Job.id).where(Job.id.in_(map(UUID, listed))))
        return {str(job_id) for job_id in found}


async def _delete(test_engine: AsyncEngine, job_ids: Collection[str]) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id.in_(map(UUID, job_ids))))
        await db.commit()


@pytest.mark.asyncio
async def test_ended_and_running_jobs_are_deleted_together(
    world: DeleteWorld, test_engine: AsyncEngine, manager: JobManager
) -> None:
    async with user_simulation(root=jobs_page) as browser:
        await _open(browser, world)
        assert _action(browser, "delete-jobs") == (False, "")
        _tick(browser, world.ended, world.running, world.waiting)
        assert _action(browser, "delete-jobs") == (True, "3")

        browser.find(marker="delete-jobs").click()
        await browser.should_see("Delete these 3 jobs with all their findings?")
        for question in ("Ended question", "Running question", "Waiting question"):
            await browser.should_see(kind=ui.item_label, content=question)
        await browser.should_see("2 of them have not ended and will be cancelled first.")
        await browser.should_see(
            "Their reports, findings, chats and files are deleted for everyone who can see "
            "them. This cannot be undone."
        )
        assert await _left(test_engine, world) >= {world.ended, world.running, world.waiting}

        browser.find("Delete 3 jobs").click()
        await browser.should_see("Deleted 3 jobs", retries=100)
        await _until(lambda: [row["job_id"] for row in _table(browser).rows] == [world.failed])
        assert _action(browser, "delete-jobs") == (False, "")
    assert await _left(test_engine, world) == {world.failed, world.strangers}


@pytest.mark.asyncio
async def test_another_users_ticked_job_is_neither_named_nor_deleted(
    world: DeleteWorld, test_engine: AsyncEngine
) -> None:
    """Ids no job has, or that are no ids at all, answer like another user's
    job, so ticking one cannot tell whether a job exists."""
    async with user_simulation(root=jobs_page) as browser:
        await _open(browser, world)
        for forged in (world.strangers, str(uuid4()), "no-id"):
            _tick(browser, forged)
            browser.find(marker="delete-jobs").click()
            await _until(lambda: _table(browser).selected == [])
            await browser.should_not_see("This cannot be undone.")

        _tick(browser, world.ended, world.strangers)
        browser.find(marker="delete-jobs").click()
        await browser.should_see("Delete this job with all its findings?")
        await browser.should_not_see(kind=ui.item_label, content="Private research")
        browser.find("Delete 1 job").click()
        await browser.should_see("Deleted 1 job", retries=100)
    assert world.ended not in await _left(test_engine, world)
    assert world.strangers in await _left(test_engine, world)


@pytest.mark.asyncio
async def test_a_reader_who_signed_out_in_another_tab_deletes_nothing(
    world: DeleteWorld, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=jobs_page) as browser:
        client = await _open(browser, world)
        _tick(browser, world.ended)
        with client:
            app.storage.user.clear()
        browser.find(marker="delete-jobs").click()
        await _until(lambda: _table(browser).selected == [])
        await browser.should_not_see("This cannot be undone.")
    assert world.ended in await _left(test_engine, world)


@pytest.mark.asyncio
async def test_a_job_that_changed_hands_while_the_dialog_was_open_stays(
    world: DeleteWorld, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=jobs_page) as browser:
        await _open(browser, world)
        _tick(browser, world.ended, world.failed)
        browser.find(marker="delete-jobs").click()
        await browser.should_see("Delete 2 jobs")
        async with AsyncSession(test_engine) as db:
            strangers = await db.get_one(Job, UUID(world.strangers))
            taken = await db.get_one(Job, UUID(world.ended))
            taken.owner_id = strangers.owner_id
            await db.commit()
        browser.find("Delete 2 jobs").click()
        await browser.should_see('Could not delete "Ended question"', retries=100)
    assert world.ended in await _left(test_engine, world)
    assert world.failed not in await _left(test_engine, world)


@pytest.mark.asyncio
async def test_a_job_that_fails_to_delete_is_named_and_the_others_go(
    world: DeleteWorld,
    test_engine: AsyncEngine,
    manager: JobManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delete_job = manager.delete_job

    async def fail_for_the_first(job_id: str) -> None:
        if job_id == world.ended:
            raise RuntimeError("disk gone")
        await delete_job(job_id)

    monkeypatch.setattr(manager, "delete_job", fail_for_the_first)
    async with user_simulation(root=jobs_page) as browser:
        await _open(browser, world)
        _tick(browser, world.ended, world.failed)
        browser.find(marker="delete-jobs").click()
        await browser.should_see("Delete 2 jobs")
        browser.find("Delete 2 jobs").click()
        await browser.should_see('Deleted 1 job. Could not delete "Ended question"', retries=100)
        await _until(lambda: world.failed not in {row["job_id"] for row in _table(browser).rows})
    assert world.ended in await _left(test_engine, world)


@pytest.mark.asyncio
async def test_one_running_job_offers_to_stop_or_cancel_it(world: DeleteWorld) -> None:
    async with user_simulation(root=jobs_page) as browser:
        await _open(browser, world)
        _tick(browser, world.running)
        browser.find(marker="delete-jobs").click()
        await browser.should_see("End or delete job")
        await browser.should_see(CANCEL_CHOICE)


@pytest.mark.asyncio
async def test_share_acts_on_one_ticked_job(world: DeleteWorld) -> None:
    async with user_simulation(root=jobs_page) as browser:
        await _open(browser, world)
        reason = "Tick exactly one job to share it"
        button = browser.find(kind=ui.button, marker="share-job").elements.pop()
        assert (_action(browser, "share-job"), button.props["aria-label"]) == ((False, ""), reason)
        _tick(browser, world.ended)
        assert _action(browser, "share-job") == (True, "1")
        assert button.props["aria-label"] == "Share the ticked job"
        browser.find(marker="share-job").click()
        await browser.should_see("Add new share")
        browser.find("Close").click()

        _tick(browser, world.failed)
        assert (_action(browser, "share-job"), button.props["aria-label"]) == ((False, ""), reason)


@pytest.mark.asyncio
async def test_ticks_survive_the_reload_unless_their_job_is_gone(
    world: DeleteWorld, test_engine: AsyncEngine
) -> None:
    """The second ticked job sits on another page, where no loaded row tells
    whether it still exists."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner_id = (await db.get_one(Job, UUID(world.ended))).owner_id
        old = [
            Job(
                owner_id=owner_id,
                research_question=f"Old question {index}",
                status="completed",
                created_at=datetime.now(UTC) - timedelta(days=1 + index),
            )
            for index in range(10)
        ]
        db.add_all(old)
        await db.commit()
        kept, gone = str(old[-1].id), str(old[-2].id)
    async with user_simulation(root=jobs_page) as browser:
        client = await _open(browser, world)
        assert kept not in {row["job_id"] for row in _table(browser).rows}
        _tick(browser, world.ended, world.failed, kept, gone)
        await tick_timers(client, 5.0)
        assert _action(browser, "delete-jobs") == (True, "4")

        await _delete(test_engine, [world.failed, gone])
        await tick_timers(client, 5.0)
        assert {row["job_id"] for row in _table(browser).selected} == {world.ended, kept}
        assert _action(browser, "delete-jobs") == (True, "2")


@pytest.mark.asyncio
async def test_jobs_shared_with_the_reader_offer_no_action(world: DeleteWorld) -> None:
    async with user_simulation(root=jobs_page) as browser:
        client = await _open(browser, world)
        shared = next(
            e
            for e in client.elements.values()
            if isinstance(e, ui.table) and any(c["name"] == "owner" for c in e.columns)
        )
        assert [row["job_id"] for row in shared.rows] == [world.strangers]
        assert shared.selection is None
        assert "actions" not in {column["name"] for column in shared.columns}


@pytest.mark.asyncio
async def test_the_actions_show_only_while_there_are_jobs(
    world: DeleteWorld, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=jobs_page) as browser:
        client = await _open(browser, world)
        await browser.should_see(marker="delete-jobs")
        await _delete(test_engine, [world.ended, world.failed, world.running, world.waiting])
        await tick_timers(client, 5.0)
        await browser.should_not_see(marker="delete-jobs")
