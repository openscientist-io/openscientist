"""Why a queued job waits, on its page, in the jobs list and in the admin
Queue tab, built in a real signed-in NiceGUI client (see ``served_page``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ElementFilter, ui
from nicegui.client import Client
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, Session, User
from openscientist.job.types import JobStatus
from openscientist.webapp_components.components.queue import FAIR_SHARE_NOTE
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.queue_panel import render_queue_panel
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage

_REASON = "Project monthly spend limit of $100.00 reached: the project has spent $120.00."


@dataclass(frozen=True)
class _Line:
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
    yield _Line(owner_token=token, owned=str(owned.id), ahead=str(ahead.id))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id.in_([ahead.id, owned.id])))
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


async def _set_reason(test_engine: AsyncEngine, job_id: str) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET queue_reason = :reason WHERE id = :id"),
            {"reason": _REASON, "id": job_id},
        )


@pytest.mark.asyncio
async def test_a_queued_job_page_says_it_waits_for_a_slot_and_its_place(
    database: Forwarder, line: _Line, served_page: ServedPage
) -> None:
    client, _ = await served_page(
        line.owner_token, lambda: job_detail_page(line.owned), lambda c: None
    )
    assert _card_lines(client) == [
        "Waiting to start",
        "Waiting for a free slot.",
        "Push notification when it starts",
        "2 of 2",
        "in line",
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
    assert f"Waiting on: {_REASON}" in _labels(client)
    lines = _card_lines(client)
    assert lines[1] == f"The queue waits on a budget limit. {_REASON}"
    assert lines[lines.index("in line") - 1] == "1 of 2"


@pytest.mark.asyncio
async def test_the_jobs_list_shows_a_queued_jobs_place_and_why(
    database: Forwarder, line: _Line, served_page: ServedPage
) -> None:
    client, _ = await served_page(line.owner_token, jobs_page, lambda c: None)
    with client:
        tables = [e for e in client.elements.values() if isinstance(e, ui.table)]
    (row,) = (row for table in tables for row in table.rows if row["job_id"] == line.owned)
    assert row["queue_place"] == "2 of 2 in line"
    assert row["queue_note"][:2] == [
        "Waiting for a free slot.",
        "Number 2 of 2 in line, 1 of 1 slots busy.",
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
