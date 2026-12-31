"""Why a queued job waits, on its page, in the jobs list and in the admin
Queue tab, built in a real signed-in NiceGUI client (see ``served_page``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ElementFilter, ui
from nicegui.client import Client
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Administrator, Job, Session, User
from openscientist.database.models.session import hash_session_token
from openscientist.job.types import JobStatus
from openscientist.webapp_components.components.queue import FAIR_SHARE_NOTE
from openscientist.webapp_components.pages import jobs_list, queue_panel
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.job_detail import queue as job_queue
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.queue_panel import render_queue_panel
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage, tick_timers

_REASON = "Project monthly spend limit of $100.00 reached: the project has spent $120.00."
_SHOWN_REASON = "The project reached its monthly cost limit."


@dataclass(frozen=True)
class _Line:
    owner_id: UUID
    owner_token: str
    owned: str
    ahead: str


@pytest_asyncio.fixture
async def line(test_engine: AsyncEngine) -> AsyncIterator[_Line]:
    """Two queued jobs from two users who ran nothing, the other user's
    queued first, and the second job's owner signed in."""
    await set_admin_settings_row(test_engine, max_concurrent_jobs=1)
    now = datetime.now(UTC)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await db.execute(delete(Job).where(Job.status == "queued"))
        owner = User(email=f"owner-{uuid4().hex}@line.test", name="Owner", is_approved=True)
        other = User(email=f"other-{uuid4().hex}@line.test", name="Other", is_approved=True)
        db.add_all([owner, other])
        await db.flush()
        ahead = Job(owner_id=other.id, research_question="Ahead in line", status="queued")
        owned = Job(owner_id=owner.id, research_question="Waiting in line", status="queued")
        db.add_all([ahead, owned])
        await db.flush()
        for job, created in ((ahead, now - timedelta(hours=1)), (owned, now)):
            await db.execute(
                text("UPDATE jobs SET created_at = :created WHERE id = :id"),
                {"created": created, "id": job.id},
            )
        login, token = Session.issue(user_id=owner.id, expires_at=now + timedelta(days=1))
        db.add(login)
        await db.commit()
    yield _Line(owner_id=owner.id, owner_token=token, owned=str(owned.id), ahead=str(ahead.id))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id.in_([ahead.id, owned.id])))
        await db.execute(delete(Administrator).where(Administrator.user_id == owner.id))
        await db.execute(delete(User).where(User.id.in_([owner.id, other.id])))
        await db.commit()
    await reset_admin_settings_row(test_engine)


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A manager whose one slot a job holds."""

    async def get_job(job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=JobStatus.QUEUED)

    monkeypatch.setattr(
        web_app._state,
        "job_manager",
        SimpleNamespace(
            jobs_dir=tmp_path, get_job=get_job, busy_job_ids=lambda: frozenset({"busy-job"})
        ),
    )


def _card_lines(client: Client) -> list[str]:
    with client:
        cards = list(ElementFilter(marker="queue-card"))
        return [
            label.text
            for card in cards
            for label in card.descendants()
            if isinstance(label, ui.label)
        ]


def _labels(client: Client) -> list[str]:
    with client:
        return [e.text for e in client.elements.values() if isinstance(e, ui.label)]


def _queue_timer(client: Client) -> ui.timer:
    """The job page's queue card timer, whose ticks the test fires by hand."""
    with client:
        (timer,) = (
            element
            for element in client.elements.values()
            if isinstance(element, ui.timer)
            and element.callback is not None
            and element.callback.__qualname__.startswith("render_queue_panel.")
        )
    return timer


async def _failing_read(*_args: object) -> None:
    raise ConnectionError("the database is gone")


async def _set_status(test_engine: AsyncEngine, job_id: str, status: str) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET status = :status WHERE id = :id"),
            {"status": status, "id": job_id},
        )


async def _set_reason(test_engine: AsyncEngine, job_id: str) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET queue_reason = :reason WHERE id = :id"),
            {"reason": _REASON, "id": job_id},
        )


@pytest.mark.asyncio
async def test_a_queued_job_page_says_it_waits_for_a_slot_without_its_place(
    database: Forwarder, line: _Line, served_page: ServedPage
) -> None:
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    assert _card_lines(client) == [
        "Waiting to start",
        "Waiting for a free slot.",
        "Push notification when it starts",
        "1 of 1",
        "slots busy",
        FAIR_SHARE_NOTE,
    ]


@pytest.mark.asyncio
async def test_a_budget_held_job_page_keeps_its_reason_badge_and_explains_the_hold(
    database: Forwarder, line: _Line, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET created_at = now() - interval '2 hours' WHERE id = :id"),
            {"id": line.owned},
        )
    await _set_reason(test_engine, line.owned)
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    assert f"Waiting on: {_SHOWN_REASON}" in _labels(client)
    lines = _card_lines(client)
    assert lines[1] == f"The queue waits on a budget limit. {_SHOWN_REASON}"


@pytest.mark.asyncio
async def test_the_jobs_list_explains_a_queued_job_without_its_place(
    database: Forwarder, line: _Line, served_page: ServedPage
) -> None:
    client, _ = await served_page(line.owner_token, jobs_page, lambda c: None)
    await tick_timers(client, 5.0)
    with client:
        tables = [e for e in client.elements.values() if isinstance(e, ui.table)]
    (row,) = (row for table in tables for row in table.rows if row["job_id"] == line.owned)
    assert "queue_wait" not in row
    assert row["queue_note"] == [
        "Waiting for a free slot.",
        "1 of 1 slots busy.",
        FAIR_SHARE_NOTE,
    ]


@pytest.mark.asyncio
async def test_the_admin_queue_tab_lists_every_queued_job_in_order(
    database: Forwarder, line: _Line, served_page: ServedPage, admin_token: str
) -> None:
    client, _ = await served_page(admin_token, lambda: render_queue_panel("unused"), lambda c: None)
    with client:
        (table,) = ElementFilter(kind=ui.table, marker="admin-queue-table")
    assert [(row["position"], row["job_id"]) for row in table.rows] == [
        (1, line.ahead),
        (2, line.owned),
    ]
    assert {row["waits_on"] for row in table.rows} == {"a free slot"}
    assert "1 of 1 slots busy, 2 jobs queued." in " ".join(_labels(client))


@pytest.mark.asyncio
async def test_an_owner_without_notifications_gets_a_button_to_turn_them_on(
    database: Forwarder, line: _Line, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET ntfy_enabled = false WHERE id = :id"), {"id": line.owner_id}
        )
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    with client:
        (card,) = ElementFilter(marker="queue-card")
        buttons = [e.text for e in card.descendants() if isinstance(e, ui.button)]
    assert buttons == ["Notify me when it starts"]
    assert "Push notification when it starts" not in _card_lines(client)


@pytest.mark.asyncio
async def test_an_admin_sees_why_each_job_ahead_goes_first(
    database: Forwarder, line: _Line, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(Administrator(user_id=line.owner_id))
        await db.commit()
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    lines = _card_lines(client)
    assert "Admin view" in lines
    assert "0.0 h" in lines
    assert lines[lines.index("ahead from priority users") - 1] == "0"
    assert lines[lines.index("ahead with fewer slot hours") - 1] == "0"
    assert lines[lines.index("ahead by queuing earlier") - 1] == "1"


@pytest.mark.asyncio
async def test_recent_runs_give_a_rough_wait_on_the_page_and_in_the_list(
    database: Forwarder, line: _Line, served_page: ServedPage, test_engine: AsyncEngine
) -> None:
    # Runs older than the fair-share window leave the order as it is.
    ended = datetime.now(UTC) - timedelta(days=3)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        past = User(email=f"past-{uuid4().hex}@line.test", name="Past", is_approved=True)
        db.add(past)
        await db.flush()
        runs = [
            Job(owner_id=past.id, research_question="An older question", status="completed")
            for _ in range(12)
        ]
        db.add_all(runs)
        await db.flush()
        for run in runs:
            await db.execute(
                text("UPDATE jobs SET started_at = :started, ended_at = :ended WHERE id = :id"),
                {"started": ended - timedelta(hours=1), "ended": ended, "id": run.id},
            )
        await db.commit()
    try:
        client, _ = await served_page(
            line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
        )
        assert "rough wait, from recent runs" in _card_lines(client)
        listed, _ = await served_page(line.owner_token, jobs_page, lambda c: None)
        await tick_timers(listed, 5.0)
        with listed:
            tables = [e for e in listed.elements.values() if isinstance(e, ui.table)]
        (row,) = (row for table in tables for row in table.rows if row["job_id"] == line.owned)
        assert row["queue_wait"] in _card_lines(client)
        assert row["queue_note"][-1].startswith("Recent run times suggest it starts ")
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Job).where(Job.owner_id == past.id))
            await db.execute(delete(User).where(User.id == past.id))
            await db.commit()


@pytest.mark.asyncio
async def test_the_card_follows_the_queue_and_leaves_once_the_job_starts(
    database: Forwarder,
    line: _Line,
    served_page: ServedPage,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    timer = _queue_timer(client)
    tick = timer.callback
    assert tick is not None

    with monkeypatch.context() as patched:
        patched.setattr(job_queue, "read_queue", _failing_read)
        with client:
            await tick()
    assert "Waiting for a free slot." in _card_lines(client)
    with client:
        await tick()
    assert "Waiting for a free slot." in _card_lines(client)

    await _set_reason(test_engine, line.ahead)
    with client:
        await tick()
    assert _card_lines(client)[1] == f"The queue waits on a budget limit. {_SHOWN_REASON}"

    await _set_status(test_engine, line.owned, "running")
    with client:
        await tick()
    assert _card_lines(client) == []
    assert timer.active is False


@pytest.mark.asyncio
async def test_a_job_page_whose_queue_cannot_be_read_still_loads(
    database: Forwarder, line: _Line, served_page: ServedPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_queue, "read_queue", _failing_read)
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    assert _card_lines(client) == []
    assert "Waiting in line" in _labels(client)


@pytest.mark.asyncio
async def test_the_jobs_list_loads_without_queue_notes_when_the_queue_cannot_be_read(
    database: Forwarder, line: _Line, served_page: ServedPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs_list, "read_queue", _failing_read)
    client, _ = await served_page(line.owner_token, jobs_page, lambda c: None)
    await tick_timers(client, 5.0)
    with client:
        tables = [e for e in client.elements.values() if isinstance(e, ui.table)]
    (row,) = (row for table in tables for row in table.rows if row["job_id"] == line.owned)
    assert "queue_note" not in row


@pytest.mark.asyncio
async def test_the_queue_tab_shows_nothing_to_a_user_who_is_not_an_admin(
    database: Forwarder, line: _Line, served_page: ServedPage
) -> None:
    client, _ = await served_page(
        line.owner_token, lambda: render_queue_panel("unused"), lambda c: None
    )
    with client:
        assert list(ElementFilter(marker="admin-queue-table")) == []


@pytest.mark.asyncio
async def test_the_queue_tab_says_when_the_queue_cannot_be_read(
    database: Forwarder,
    line: _Line,
    served_page: ServedPage,
    admin_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(queue_panel, "read_queue", _failing_read)
    client, _ = await served_page(admin_token, lambda: render_queue_panel("unused"), lambda c: None)
    assert "The queue could not be read. Check server logs." in _labels(client)


@pytest.mark.asyncio
async def test_the_queue_tab_stops_refreshing_once_its_admin_loses_the_role(
    database: Forwarder,
    line: _Line,
    served_page: ServedPage,
    admin_token: str,
    test_engine: AsyncEngine,
) -> None:
    async with test_engine.connect() as conn:
        admin_id = (
            await conn.execute(
                text("SELECT user_id FROM sessions WHERE token_hash = :hash"),
                {"hash": hash_session_token(admin_token)},
            )
        ).scalar_one()
    client, _ = await served_page(
        admin_token, lambda: render_queue_panel(str(admin_id)), lambda c: None
    )
    with client:
        (timer,) = (
            element
            for element in client.elements.values()
            if isinstance(element, ui.timer)
            and element.callback is not None
            and element.callback.__name__ == "guarded_refresh"
        )
    refresh = timer.callback
    assert refresh is not None
    with client:
        await refresh()
    assert timer.active is True
    async with test_engine.begin() as conn:
        await conn.execute(text("DELETE FROM administrators WHERE user_id = :id"), {"id": admin_id})
    with client:
        await refresh()
    assert timer.active is False
