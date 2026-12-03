"""A pending update holds the job queue, and the started-job count it waits on."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openscientist.budget import BudgetVerdict
from openscientist.database.models import Job, User
from openscientist.job_manager import JobManager, JobStatus
from openscientist.update_gate import StartedJobs, UpdateGate, count_started_jobs
from openscientist.update_handoff import Phase, UpdateFolder, UpdateStatus
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row


@pytest_asyncio.fixture
async def session(test_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    await set_admin_settings_row(test_engine, max_concurrent_jobs=2)
    async with async_sessionmaker(test_engine, expire_on_commit=False)() as db_session:
        yield db_session
    await reset_admin_settings_row(test_engine)


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> AsyncIterator[User]:
    user = User(email=f"owner-{uuid4().hex[:12]}@example.com", name="Owner")
    session.add(user)
    await session.commit()
    yield user
    await session.execute(delete(Job).where(Job.owner_id == user.id))
    await session.execute(delete(User).where(User.id == user.id))
    await session.commit()


async def _job(session: AsyncSession, owner: User, status: JobStatus) -> UUID:
    job = Job(research_question="Q?", owner_id=owner.id, status=status.value, short_title="Hold")
    session.add(job)
    await session.commit()
    return job.id


def _manager(tmp_path: Path) -> JobManager:
    folder = UpdateFolder(tmp_path / "update")
    folder.request_dir.mkdir(parents=True)
    with patch("openscientist.job_manager.list_jobs", new_callable=AsyncMock, return_value=[]):
        return JobManager(jobs_dir=tmp_path / "jobs", update_gate=UpdateGate(folder))


async def _status(session: AsyncSession, job_id: UUID) -> str:
    return str(await session.scalar(select(Job.status).where(Job.id == job_id)))


_PRICED = BudgetVerdict(ok=True, limit=None, message=None)


@pytest.mark.asyncio
async def test_a_pending_update_holds_the_queue_until_it_ends(
    tmp_path: Path, session: AsyncSession, owner: User
) -> None:
    await session.execute(delete(Job).where(Job.status == JobStatus.QUEUED.value))
    await session.commit()
    job_id = await _job(session, owner, JobStatus.QUEUED)
    manager = _manager(tmp_path)
    gate = manager.update_gate
    assert gate.update_now("v0.3.0", "ada@lab.org")

    with (
        patch.object(manager, "_run_job"),
        patch("openscientist.job_manager.check_budget", new_callable=AsyncMock) as budget,
    ):
        budget.return_value = _PRICED
        assert await asyncio.to_thread(manager._start_next_queued_job) is False
        assert str(job_id) not in manager._running_jobs

        request = gate.folder.read_request()
        assert request is not None
        gate.folder.write_status(
            UpdateStatus(request.id, "v0.3.0", Phase.FAILED, "", "", request.requested_at)
        )
        assert await asyncio.to_thread(manager._start_next_queued_job) is True
        assert str(job_id) in manager._running_jobs


@pytest.mark.asyncio
async def test_a_job_started_during_a_wait_is_queued(
    tmp_path: Path, session: AsyncSession, owner: User
) -> None:
    job_id = await _job(session, owner, JobStatus.PENDING)
    manager = _manager(tmp_path)
    assert manager.update_gate.update_when_quiet("v0.3.0", "ada@lab.org")

    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager.start_job, str(job_id))

    assert str(job_id) not in manager._running_jobs
    assert await _status(session, job_id) == JobStatus.QUEUED.value


@pytest.mark.asyncio
async def test_no_report_is_regenerated_while_an_update_is_pending(
    tmp_path: Path, session: AsyncSession, owner: User
) -> None:
    job_id = await _job(session, owner, JobStatus.COMPLETED)
    manager = _manager(tmp_path)
    assert manager.update_gate.update_when_quiet("v0.3.0", "ada@lab.org")

    with pytest.raises(ValueError, match="an update to v0.3.0 is pending"):
        await manager.regenerate_report(str(job_id))


@pytest.mark.asyncio
async def test_started_jobs_are_counted_across_users(session: AsyncSession, owner: User) -> None:
    await session.execute(
        delete(Job).where(
            Job.status.in_(
                [
                    JobStatus.RUNNING.value,
                    JobStatus.GENERATING_REPORT.value,
                    JobStatus.AWAITING_FEEDBACK.value,
                ]
            )
        )
    )
    await session.commit()
    for status in (
        JobStatus.RUNNING,
        JobStatus.GENERATING_REPORT,
        JobStatus.AWAITING_FEEDBACK,
        JobStatus.AWAITING_FEEDBACK,
        JobStatus.QUEUED,
        JobStatus.COMPLETED,
    ):
        await _job(session, owner, status)

    assert await count_started_jobs() == StartedJobs(busy=2, awaiting_feedback=2)
