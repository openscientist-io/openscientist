"""The job page tells why a job was cancelled and when its findings cannot be
loaded."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Finding, Job, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage

LabelsOf = Callable[..., Awaitable[list[str]]]


@pytest_asyncio.fixture
async def labels_of(
    database: Forwarder,
    test_engine: AsyncEngine,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[LabelsOf]:
    """The labels on the page of a job with the given columns and findings,
    read as its owner."""
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    users: list[UUID] = []

    async def build(*findings: Finding, **columns: str | None) -> list[str]:
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            owner = User(email=f"owner-{uuid4().hex}@notices.test", name="Owner", is_approved=True)
            db.add(owner)
            await db.flush()
            users.append(owner.id)
            job = Job(owner_id=owner.id, research_question="What does the page say?", **columns)
            login, token = Session.issue(
                user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
            )
            db.add_all([job, login])
            await db.flush()
            for finding in findings:
                finding.job_id = job.id
            db.add_all(findings)
            await db.commit()
        client, _ = await served_page(token, lambda: job_detail_page(str(job.id)), lambda c: None)
        return [e.text for e in client.elements.values() if isinstance(e, ui.label)]

    yield build
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id.in_(users)))
        await db.execute(delete(User).where(User.id.in_(users)))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "shown"),
    [("Wrong dataset attached", "Wrong dataset attached"), (None, "No reason provided")],
)
async def test_a_cancelled_job_tells_why(
    labels_of: LabelsOf, reason: str | None, shown: str
) -> None:
    labels = await labels_of(status="cancelled", cancellation_reason=reason)
    assert "Job Cancelled" in labels
    assert shown in labels


_UNAVAILABLE = "Knowledge state is unavailable. Please refresh the page."


@pytest.mark.asyncio
@pytest.mark.parametrize(("data", "unavailable"), [(["not an object"], True), ({}, False)])
async def test_a_finding_that_cannot_be_read_is_reported(
    labels_of: LabelsOf, data: object, unavailable: bool
) -> None:
    finding = Finding(
        iteration=1, text="A finding", finding_type="observation", source="agent", data=data
    )
    labels = await labels_of(finding, status="completed")
    assert (_UNAVAILABLE in labels) is unavailable
