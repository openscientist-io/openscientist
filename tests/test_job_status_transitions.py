"""Job status writes apply only from the statuses the transition table allows
(plans/job-status-transitions.md), on real database rows."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Protocol, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from openscientist import web_app
from openscientist.database.models import Job, User
from openscientist.job.repository import set_job_status
from openscientist.job.types import STOPPED_BY_USER
from openscientist.job_container.runner import ContainerGone
from openscientist.job_manager import (
    JobInfo,
    JobManager,
    JobStatus,
    JobStatusUpdateResult,
    _load_progress_from_knowledge_state,
)
from openscientist.orchestrator.discovery import (
    _DiscoveryCancelledError,
    regenerate_report_async,
    run_discovery_async,
)
from openscientist.orchestrator.iteration import update_job_status
from openscientist.orchestrator.report import (
    _begin_report_phase,
    _persist_final_status,
    _ReportOutcome,
)
from openscientist.webapp_components.components import badges, common, dialogs
from openscientist.webapp_components.pages.job_detail import feedback
from openscientist.webapp_components.utils import client_guard
from openscientist.webapp_components.utils.permissions import JobAccess
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row


class MakeJob(Protocol):
    async def __call__(self, status: JobStatus, error: str | None = None) -> UUID: ...


@pytest.fixture(autouse=True)
def _no_knowledge_state_progress():
    with patch(
        "openscientist.job_manager._load_progress_from_knowledge_state", return_value=(0, 0)
    ):
        yield


@pytest_asyncio.fixture(autouse=True)
async def admin_settings_row(test_engine: AsyncEngine):
    """The ``_manager`` helper edits the slot cap row, which the suite holds at
    the defaults between tests."""
    try:
        yield
    finally:
        await reset_admin_settings_row(test_engine)


@pytest_asyncio.fixture
async def make_job(test_engine: AsyncEngine) -> AsyncGenerator[MakeJob, None]:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    created: list[UUID] = []

    async def _make(status: JobStatus, error: str | None = None) -> UUID:
        job = Job(research_question=f"In {status.value}?", status=status.value)
        job.error_message = error
        async with factory() as session:
            session.add(job)
            await session.commit()
        created.append(job.id)
        return job.id

    yield _make
    async with factory() as session:
        await session.execute(delete(Job).where(Job.id.in_(created)))
        await session.commit()


class OwnJob(Protocol):
    async def __call__(self, status: JobStatus) -> tuple[UUID, UUID]: ...


@pytest_asyncio.fixture
async def owned_job(
    test_engine: AsyncEngine,
) -> AsyncGenerator[OwnJob, None]:
    """Committed jobs owned by a committed user, so the user's RLS session sees them."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    created: list[tuple[UUID, UUID]] = []

    async def _make(status: JobStatus) -> tuple[UUID, UUID]:
        async with factory() as session:
            owner = User(email=f"owner-{uuid4().hex}@status.test", name="Owner")
            session.add(owner)
            await session.flush()
            job = Job(owner_id=owner.id, research_question="Does it resume?", status=status.value)
            session.add(job)
            await session.commit()
        created.append((job.id, owner.id))
        return job.id, owner.id

    yield _make
    for job_id, owner_id in created:
        async with factory.begin() as conn:
            await conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": job_id})
            await conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": owner_id})


async def _status(test_engine: AsyncEngine, job_id: UUID) -> str:
    return (await _ending(test_engine, job_id))[0]


async def _ending(test_engine: AsyncEngine, job_id: UUID) -> tuple[str, str | None]:
    async with test_engine.connect() as conn:
        row = (
            await conn.execute(select(Job.status, Job.error_message).where(Job.id == job_id))
        ).one()
    return str(row.status), row.error_message


async def _started_at(test_engine: AsyncEngine, job_id: UUID) -> datetime | None:
    async with test_engine.connect() as conn:
        return (await conn.execute(select(Job.started_at).where(Job.id == job_id))).scalar_one()


@pytest.fixture
def runner() -> Iterator[MagicMock]:
    """The container runner, which launches nothing. A launched container
    reports a crash at once, so a worker that should not have launched ends fast."""
    fake = MagicMock()
    fake.get_exit_code.return_value = 1
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=fake),
        patch("openscientist.job_manager.time.sleep"),
    ):
        yield fake


async def _manager(tmp_path: Path, test_engine: AsyncEngine, max_concurrent: int = 1) -> JobManager:
    """A manager whose slot cap the row carries, at ``max_concurrent``."""
    await set_admin_settings_row(test_engine, max_concurrent_jobs=max_concurrent)
    return JobManager(jobs_dir=tmp_path)


async def test_building_a_job_manager_changes_no_job(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    """A CLI command or a dev reload builds one while the web's jobs run."""
    running = await make_job(JobStatus.RUNNING)
    await _manager(tmp_path, test_engine)
    assert await _status(test_engine, running) == "running"
    runner.cleanup.assert_not_called()


async def test_a_job_cancelled_before_its_worker_begins_is_not_launched(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.QUEUED)
    await manager.cancel_job(str(job))
    with patch.object(manager, "_start_next_queued_job"):
        await asyncio.to_thread(manager._run_job_in_container, str(job))
    runner.launch.assert_not_called()
    assert await _status(test_engine, job) == "cancelled"


async def test_a_launch_crash_fails_the_job_and_starts_the_next_one(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock, monkeypatch
) -> None:
    """A crash while launching the container fails the job with that error, frees
    its slot, and starts the next queued job."""
    monkeypatch.setattr("openscientist.version._commit", None)
    manager = await _manager(tmp_path, test_engine, max_concurrent=2)
    crasher = await make_job(JobStatus.QUEUED)
    next_up = await make_job(JobStatus.QUEUED)
    runner.launch.side_effect = RuntimeError("docker launch failed")
    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager._run_job_in_container, str(crasher))
    status, error = await _ending(test_engine, crasher)
    assert status == "failed"
    assert "docker launch failed" in (error or "")
    assert str(crasher) not in manager._running_jobs
    assert str(next_up) in manager._running_jobs


async def test_deleting_a_job_its_worker_polls_frees_the_slot_for_the_next(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A job cancelled and deleted between two polls leaves its worker no row to
    read, and the worker ends at its next poll rather than at the agent timeout."""
    real_sleep = time.sleep
    polling = threading.Event()
    deleted_between_polls = threading.Event()

    def poll_sleep(_seconds: float) -> None:
        polling.set()
        deleted_between_polls.wait(timeout=10)
        real_sleep(0.01)

    runner = MagicMock()
    runner.get_exit_code.return_value = None
    manager = await _manager(tmp_path, test_engine)
    deleted = await make_job(JobStatus.QUEUED)
    next_up = await make_job(JobStatus.QUEUED)
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.job_manager.time.sleep", side_effect=poll_sleep),
        patch("openscientist.job_manager.get_container_manager"),
    ):
        await asyncio.to_thread(manager.start_job, str(deleted))
        assert await asyncio.to_thread(polling.wait, 10)
        await manager.cancel_job(str(deleted))
        await manager.delete_job(str(deleted))
        deleted_between_polls.set()

        # The worker leaves the slot before it starts the next job.
        deadline = time.monotonic() + 2
        while str(next_up) not in manager._running_jobs and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert str(deleted) not in manager._running_jobs
        assert str(next_up) in manager._running_jobs

        next_worker = manager._running_jobs[str(next_up)]
        await manager.cancel_job(str(next_up))
        await asyncio.to_thread(next_worker.join, 10)
        assert not next_worker.is_alive()


@pytest.mark.parametrize(
    ("gone", "ending"),
    [
        (ContainerGone.GONE, "Agent container disappeared before writing terminal status"),
        (
            ContainerGone.DEAD,
            "Agent container ended without an exit code before writing terminal status",
        ),
        (ContainerGone.IMAGE_MISSING, "Agent image could not be pulled"),
    ],
)
async def test_an_agent_container_ended_without_an_exit_code_fails_its_running_job(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    runner: MagicMock,
    gone: ContainerGone,
    ending: str,
) -> None:
    """A container removed, or a run that ended without starting, before writing
    an ending would leave the job running with no worker, so the worker fails
    it the way it fails a crashed one."""
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.QUEUED)
    runner.get_exit_code.return_value = gone
    with patch.object(manager, "_start_next_queued_job"):
        await asyncio.to_thread(manager._run_job_in_container, str(job))
    assert await _ending(test_engine, job) == ("failed", ending)
    assert str(job) not in manager._running_jobs


@pytest.mark.parametrize(
    ("status", "run_mode", "asked", "runs"),
    [
        (JobStatus.QUEUED, "discovery", 8, 3),
        (JobStatus.PENDING, "discovery", 8, 3),
        (JobStatus.QUEUED, "discovery", 2, 2),
        (JobStatus.COMPLETED, "report_only", 8, 8),
    ],
)
async def test_a_waiting_job_over_a_lowered_cap_starts_at_the_cap(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    runner: MagicMock,
    status: JobStatus,
    run_mode: str,
    asked: int,
    runs: int,
) -> None:
    """The container reads the job's iterations once, at launch, so the web
    lowers a waiting job to the cap before it launches. A report regeneration
    runs no iteration and keeps the count the job ran with."""
    from openscientist.async_tasks import run_sync
    from openscientist.job.repository import get_job

    manager = await _manager(tmp_path, test_engine)
    await set_admin_settings_row(test_engine, max_iterations=3)
    job = await make_job(status)
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET max_iterations = :asked WHERE id = :id"),
            {"asked": asked, "id": job},
        )
    launched_with: list[int] = []

    def launch(job_id: str, job_dir: Path, **_: object) -> None:
        row = run_sync(get_job(job_id))
        assert row is not None
        launched_with.append(row.max_iterations)

    runner.launch.side_effect = launch
    with patch.object(manager, "_start_next_queued_job"):
        await asyncio.to_thread(manager._run_job_in_container, str(job), run_mode=run_mode)
    assert launched_with == [runs]


async def test_cancelling_a_started_queued_job_keeps_its_slot_and_stops_it(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    """The job's thread is live, so it keeps counting against max_concurrent."""
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.QUEUED)
    manager._running_jobs[str(job)] = MagicMock()
    with patch.object(manager, "_start_next_queued_job"):
        await manager.cancel_job(str(job))
    assert str(job) in manager._running_jobs
    runner.stop.assert_called_once_with(str(job))


async def test_a_started_queued_job_is_not_picked_again(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine, max_concurrent=2)
    job = await make_job(JobStatus.QUEUED)
    own_thread = MagicMock()
    manager._running_jobs[str(job)] = own_thread
    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager._start_next_queued_job)
    assert manager._running_jobs[str(job)] is own_thread


async def test_the_oldest_queued_job_starts_first(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine)
    older = await make_job(JobStatus.QUEUED)
    newer = await make_job(JobStatus.QUEUED)
    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager._start_next_queued_job)
    assert str(older) in manager._running_jobs
    assert str(newer) not in manager._running_jobs


async def test_a_queued_job_waits_while_a_slot_is_taken(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A full manager leaves queued jobs queued instead of overrunning its limit."""
    manager = await _manager(tmp_path, test_engine, max_concurrent=1)
    job = await make_job(JobStatus.QUEUED)
    manager._running_jobs["busy-job"] = MagicMock()
    assert manager._start_next_queued_job() is False
    assert str(job) not in manager._running_jobs
    assert await _status(test_engine, job) == "queued"


async def test_a_job_waiting_for_feedback_can_be_cancelled(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.AWAITING_FEEDBACK)
    manager._running_jobs[str(job)] = MagicMock()
    with patch.object(manager, "_start_next_queued_job"):
        await manager.cancel_job(str(job))
    assert await _status(test_engine, job) == "cancelled"
    runner.stop.assert_called_once_with(str(job))


@pytest.mark.parametrize("finished", [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED])
async def test_cancelling_a_finished_job_fails_loudly(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    runner: MagicMock,
    finished: JobStatus,
) -> None:
    """An ended job refuses a late cancel and keeps its recorded ending."""
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(finished)
    with pytest.raises(ValueError, match="already ended"):
        await manager.cancel_job(str(job))
    assert await _status(test_engine, job) == finished.value
    runner.stop.assert_not_called()


@pytest.mark.parametrize("finished", [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED])
async def test_start_job_refuses_a_finished_job(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, finished: JobStatus
) -> None:
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(finished)
    with pytest.raises(ValueError, match="cannot be started"):
        await asyncio.to_thread(manager.start_job, str(job))
    assert str(job) not in manager._running_jobs
    assert await _status(test_engine, job) == finished.value


async def test_starting_a_job_that_stopped_waiting_fails_loudly(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A job cancelled right before the queue write is not started, and the error says so."""
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.PENDING)
    manager._running_jobs["busy-job"] = MagicMock()
    with patch(
        "openscientist.job_manager.set_job_status",
        new_callable=AsyncMock,
        return_value=JobStatusUpdateResult(),
    ):
        with pytest.raises(ValueError, match="stopped waiting"):
            await asyncio.to_thread(manager.start_job, str(job))
    assert str(job) not in manager._running_jobs
    assert await _status(test_engine, job) == "pending"


@pytest.mark.parametrize(
    ("web_status", "web_error", "outcome"),
    [
        (JobStatus.CANCELLED, None, _ReportOutcome(success=True, error="")),
        (JobStatus.FAILED, "Job timed out", _ReportOutcome(success=False, error="report")),
    ],
)
async def test_the_containers_result_does_not_overwrite_the_webs_ending(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    web_status: JobStatus,
    web_error: str | None,
    outcome: _ReportOutcome,
) -> None:
    """A cancel or a web timeout lands before the container's final write."""
    job = await make_job(web_status, web_error)
    await _persist_final_status(tmp_path / str(job), outcome)
    assert await _ending(test_engine, job) == (web_status.value, web_error)


async def test_the_webs_late_failure_does_not_overwrite_a_completed_job(
    make_job: MakeJob, test_engine: AsyncEngine
) -> None:
    """The container finished just before the web's timeout or crash check."""
    job = await make_job(JobStatus.COMPLETED)
    result = await set_job_status(
        str(job),
        JobStatus.FAILED,
        allowed_from=JobManager.STARTED_STATUSES,
        error_message="Job timed out",
    )
    assert not result.applied
    assert await _status(test_engine, job) == "completed"


async def test_a_status_write_that_cannot_reach_the_database_raises(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A database failure reaches the caller, and the owner is not told about a
    move that never happened."""
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.RUNNING)
    with (
        patch("openscientist.job_manager.run_sync", side_effect=RuntimeError("database down")),
        patch.object(manager, "_send_status_notification") as notify,
        pytest.raises(RuntimeError, match="database down"),
    ):
        manager._update_job_status(
            str(job),
            JobStatus.FAILED,
            allowed_from=JobManager.STARTED_STATUSES,
            error_message="boom",
            retry=False,
        )
    notify.assert_not_called()


async def test_startup_recovery_keeps_waiting_jobs_and_ends_started_ones(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    pending = await make_job(JobStatus.PENDING)
    queued = await make_job(JobStatus.QUEUED)
    running = await make_job(JobStatus.RUNNING)
    paused = await make_job(JobStatus.AWAITING_FEEDBACK)
    completed = await make_job(JobStatus.COMPLETED)
    manager = await _manager(tmp_path, test_engine, max_concurrent=5)
    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager.recover_after_restart)
    assert await _status(test_engine, running) == "cancelled"
    assert await _status(test_engine, paused) == "cancelled"
    assert await _status(test_engine, completed) == "completed"
    assert await _status(test_engine, pending) == "queued"
    assert await _status(test_engine, queued) == "queued"
    assert {str(pending), str(queued)} <= manager._running_jobs.keys()
    cleaned = {call.args[0] for call in runner.cleanup.call_args_list}
    assert {str(running), str(paused)} <= cleaned


@contextlib.contextmanager
def _statements() -> Iterator[list[str]]:
    """The SQL statements every engine runs inside the block."""
    ran: list[str] = []

    def record(*args: object) -> None:
        ran.append(str(args[2]))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield ran
    finally:
        event.remove(Engine, "before_cursor_execute", record)


async def test_startup_recovery_reads_no_more_for_more_ended_jobs(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine)

    async def recovery_statements() -> int:
        with (
            patch(
                "openscientist.job_manager._load_progress_from_knowledge_state",
                _load_progress_from_knowledge_state,
            ),
            _statements() as ran,
        ):
            await asyncio.to_thread(manager.recover_after_restart)
        return len(ran)

    before = await recovery_statements()
    for _ in range(5):
        await make_job(JobStatus.COMPLETED)
    assert await recovery_statements() == before


async def test_a_lost_jobs_cleanup_failure_does_not_stop_recovery(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    """A container whose cleanup crashes is still ended, and the other lost
    jobs are still processed."""
    broken = await make_job(JobStatus.RUNNING)
    other = await make_job(JobStatus.GENERATING_REPORT)

    def _cleanup(job_id: str) -> None:
        if job_id == str(broken):
            raise RuntimeError("docker daemon is down")

    runner.cleanup.side_effect = _cleanup
    manager = await _manager(tmp_path, test_engine, max_concurrent=5)
    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager.recover_after_restart)
    assert await _status(test_engine, broken) == "cancelled"
    assert await _status(test_engine, other) == "cancelled"


async def test_the_web_startup_recovers_the_jobs_the_previous_process_lost(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    """The web startup runs the restart recovery, so waiting jobs move forward
    and the jobs whose containers were lost are ended."""
    pending = await make_job(JobStatus.PENDING)
    lost = await make_job(JobStatus.RUNNING)
    previous = web_app._state.job_manager
    try:
        web_app._state.job_manager = None
        with patch.object(JobManager, "_run_job"):
            web_app._initialize_job_manager_runtime(tmp_path)
            # Recovery runs in the background, so startup does not wait on it.
            for thread in threading.enumerate():
                if thread.name == "job-recovery":
                    thread.join(timeout=30)
        manager = web_app._state.job_manager
        assert manager is not None
        assert await _status(test_engine, pending) == "queued"
        assert await _status(test_engine, lost) == "cancelled"
        assert str(pending) in manager._running_jobs
    finally:
        web_app._state.job_manager = previous


# ─── the web surfaces a refused resume ─────────────────────────────────


async def test_submitting_feedback_resumes_a_paused_job(
    owned_job: OwnJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """The feedback panel flips the job back to running and tells the user it continues."""
    job_id, owner_id = await owned_job(JobStatus.AWAITING_FEEDBACK)
    job_dir = tmp_path / str(job_id)
    job_dir.mkdir()
    with (
        patch.object(feedback, "ui") as mock_ui,
        patch.object(
            feedback,
            "current_job_access",
            AsyncMock(return_value=JobAccess(is_owner=True, can_edit=True)),
        ),
    ):
        await feedback._submit_feedback_and_continue(
            job_dir, str(job_id), str(owner_id), 1, "check the PDB route"
        )
    assert await _status(test_engine, job_id) == "running"
    mock_ui.notify.assert_called_once_with("Continuing to next iteration", type="positive")
    mock_ui.navigate.to.assert_called_once_with(f"/job/{job_id}")


async def test_feedback_for_a_job_that_ended_while_paused_keeps_its_ending(
    owned_job: OwnJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A job that ended while the panel was open is not resumed, and the user is told."""
    job_id, owner_id = await owned_job(JobStatus.CANCELLED)
    job_dir = tmp_path / str(job_id)
    job_dir.mkdir()
    with (
        patch.object(feedback, "ui") as mock_ui,
        patch.object(
            feedback,
            "current_job_access",
            AsyncMock(return_value=JobAccess(is_owner=True, can_edit=True)),
        ),
    ):
        await feedback._submit_feedback_and_continue(job_dir, str(job_id), str(owner_id), 1, "")
    assert await _status(test_engine, job_id) == "cancelled"
    mock_ui.notify.assert_called_once_with(
        "This job is no longer waiting for feedback.", type="warning"
    )
    mock_ui.navigate.to.assert_called_once_with(f"/job/{job_id}")


def _job_info(status: JobStatus) -> JobInfo:
    return JobInfo(
        job_id=str(uuid4()), research_question="Q?", status=status, created_at="2026-01-01"
    )


@pytest.mark.parametrize(
    ("status", "offers_cancel"),
    [
        (JobStatus.QUEUED, True),
        (JobStatus.RUNNING, True),
        (JobStatus.AWAITING_FEEDBACK, True),
        (JobStatus.GENERATING_REPORT, True),
        (JobStatus.COMPLETED, False),
        (JobStatus.CANCELLED, False),
    ],
)
async def test_the_bin_popup_offers_cancelling_only_while_the_job_is_active(
    status: JobStatus, offers_cancel: bool, tmp_path: Path
) -> None:
    """The bin popup offers to cancel a job that has not ended, and only to delete one that has."""
    manager = JobManager(jobs_dir=tmp_path)
    with (
        patch.object(manager, "get_job", new_callable=AsyncMock, return_value=_job_info(status)),
        patch.object(dialogs, "ui") as mock_ui,
        patch.object(badges, "ui", mock_ui),
        patch.object(common, "ui", mock_ui),
    ):
        dialog = dialogs.render_delete_dialog(str(uuid4()), manager)
        await dialog.open()
    titles = [call.args[0] for call in mock_ui.item_label.call_args_list if call.args]
    assert ("Cancel without report" in titles) is offers_cancel


@pytest.mark.parametrize(
    ("status", "cancels_first"),
    [
        (JobStatus.RUNNING, True),
        (JobStatus.GENERATING_REPORT, True),
        (JobStatus.COMPLETED, False),
    ],
)
async def test_deleting_a_job_cancels_it_only_while_it_is_active(
    status: JobStatus, cancels_first: bool, tmp_path: Path
) -> None:
    """Confirming the delete dialog cancels an active job before deleting it."""
    job_id = str(uuid4())
    owner = uuid4()
    manager = MagicMock()
    manager.ACTIVE_STATUSES = JobManager.ACTIVE_STATUSES
    manager.get_job = AsyncMock(return_value=_job_info(status))
    manager.cancel_job = AsyncMock()
    manager.delete_job = AsyncMock()
    deletes: list[Callable[[], Awaitable[None]]] = []

    def _capture_choice(
        _icon: str, _color: str, title: str, _caption: str, on_click: object
    ) -> None:
        if title == "Delete":
            deletes.append(cast("Callable[[], Awaitable[None]]", on_click))

    with (
        patch.object(dialogs, "_render_choice", _capture_choice),
        patch.object(badges, "ui"),
        patch.object(dialogs, "get_current_user_id", return_value=str(owner)),
        patch.object(
            dialogs,
            "current_job_access",
            AsyncMock(return_value=JobAccess(is_owner=True, can_edit=True)),
        ),
        patch.object(client_guard, "ui"),
        patch.object(dialogs, "ui") as mock_ui,
    ):
        dialog = dialogs.render_delete_dialog(job_id, manager)
        await dialog.open()
        [delete_job] = deletes
        await delete_job()
    if cancels_first:
        manager.cancel_job.assert_awaited_once_with(job_id)
    else:
        manager.cancel_job.assert_not_called()
    manager.delete_job.assert_awaited_once_with(job_id)
    mock_ui.notify.assert_called_once_with(
        f"Job {job_id[-8:]} deleted successfully", type="positive"
    )


async def test_a_job_id_already_in_use_is_refused_and_the_job_kept(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    job = await make_job(JobStatus.COMPLETED)
    with pytest.raises(ValueError, match="already exists"):
        await (await _manager(tmp_path, test_engine)).create_job(
            str(job), "Another question?", data_files=[]
        )
    assert await _status(test_engine, job) == "completed"


async def test_listing_jobs_by_status_returns_only_that_status(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    queued = await make_job(JobStatus.QUEUED)
    running = await make_job(JobStatus.RUNNING)
    listed = {
        job.job_id
        for job in await (await _manager(tmp_path, test_engine)).list_jobs(status=JobStatus.QUEUED)
    }
    assert str(queued) in listed
    assert str(running) not in listed


async def test_a_cancel_completes_when_the_container_cannot_be_stopped(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.RUNNING)
    manager._running_jobs[str(job)] = MagicMock()
    runner.stop.side_effect = RuntimeError("docker is unreachable")
    with patch.object(manager, "_start_next_queued_job"):
        await manager.cancel_job(str(job))
    assert await _status(test_engine, job) == "cancelled"


async def test_a_cancel_completes_when_the_owner_cannot_be_notified(
    test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        owner = User(
            email=f"ntfy-{uuid4().hex}@cancel.test",
            name="Owner",
            ntfy_enabled=True,
            ntfy_topic=f"topic-{uuid4().hex}",
        )
        session.add(owner)
        await session.flush()
        job = Job(owner_id=owner.id, research_question="Notify me?", status="running")
        session.add(job)
        await session.commit()
    try:
        with (
            patch(
                "openscientist.job_manager.notify_job_status_change",
                side_effect=RuntimeError("ntfy is down"),
            ) as notify,
            patch.object(JobManager, "_start_next_queued_job"),
        ):
            await (await _manager(tmp_path, test_engine)).cancel_job(str(job.id))
        notify.assert_called_once()
        assert await _status(test_engine, job.id) == "cancelled"
    finally:
        async with factory() as session:
            await session.execute(delete(Job).where(Job.id == job.id))
            await session.execute(delete(User).where(User.id == owner.id))
            await session.commit()


# ─── the agent's status label (plans/next-prs.md, N3 state table) ─────────


async def _label(test_engine: AsyncEngine, job_id: UUID) -> tuple[str | None, object]:
    async with test_engine.connect() as conn:
        row = (
            await conn.execute(
                select(Job.agent_status, Job.agent_status_updated_at).where(Job.id == job_id)
            )
        ).one()
    return row.agent_status, row.agent_status_updated_at


async def _set_label(test_engine: AsyncEngine, job_id: UUID, label: str) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE jobs SET agent_status = :label, agent_status_updated_at = now() "
                "WHERE id = :id"
            ),
            {"label": label, "id": job_id},
        )


async def _ended_at(test_engine: AsyncEngine, job_id: UUID) -> object:
    async with test_engine.connect() as conn:
        row = (await conn.execute(select(Job.ended_at).where(Job.id == job_id))).scalar_one()
    return row


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (JobStatus.RUNNING, JobStatus.FAILED),
        (JobStatus.RUNNING, JobStatus.CANCELLED),
        (JobStatus.AWAITING_FEEDBACK, JobStatus.CANCELLED),
    ],
)
async def test_the_web_ending_a_job_clears_its_label(
    make_job: MakeJob, test_engine: AsyncEngine, start: JobStatus, target: JobStatus
) -> None:
    """A crash, a timeout or a cancel ends the job, and the label of the work it
    was doing ends with it."""
    job = await make_job(start)
    await _set_label(test_engine, job, "Running PCA")
    result = await set_job_status(str(job), target, allowed_from=JobManager.ACTIVE_STATUSES)
    assert result.applied
    assert await _label(test_engine, job) == (None, None)


async def test_the_web_stamps_ended_at_when_it_ends_a_job(
    make_job: MakeJob, test_engine: AsyncEngine
) -> None:
    """The web owns the slot end time, so its ending write stamps the column
    the fair-share sums read, and the container's ending write would not."""
    job = await make_job(JobStatus.RUNNING)
    result = await set_job_status(str(job), JobStatus.COMPLETED, allowed_from=(JobStatus.RUNNING,))
    assert result.applied
    assert await _ended_at(test_engine, job) is not None


async def test_the_poll_backfill_stamps_the_end_the_container_wrote(
    make_job: MakeJob, test_engine: AsyncEngine
) -> None:
    """The container's ending write carries no time anymore, so the web's first
    poll that sees the end stamps it, once, and leaves the others alone."""
    from openscientist.job.repository import backfill_job_end_time

    ended = await make_job(JobStatus.COMPLETED)
    assert await backfill_job_end_time(str(ended)) == 1
    assert await _ended_at(test_engine, ended) is not None
    # A second poll and a job that is not ended change nothing.
    assert await backfill_job_end_time(str(ended)) == 0
    running = await make_job(JobStatus.RUNNING)
    assert await backfill_job_end_time(str(running)) == 0
    assert await _ended_at(test_engine, running) is None


@pytest.mark.parametrize(
    ("start", "target"),
    [
        ("running", "completed"),
        ("running", "failed"),
        ("awaiting_feedback", "failed"),
        ("running", "awaiting_feedback"),
    ],
)
async def test_the_container_ending_or_pausing_a_job_clears_its_label(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, start: str, target: str
) -> None:
    job = await make_job(JobStatus(start))
    await _set_label(test_engine, job, "Searching PubMed")
    assert await update_job_status(tmp_path / str(job), target, allowed_from=(start,))
    assert await _label(test_engine, job) == (None, None)


async def test_a_running_to_running_write_keeps_its_slot_start(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """The web stamps the slot start when a job moves to running, and a
    container write that also moves it running to running must keep it."""
    job = await make_job(JobStatus.QUEUED)
    assert await _started_at(test_engine, job) is None
    result = await set_job_status(str(job), JobStatus.RUNNING, allowed_from=(JobStatus.QUEUED,))
    assert result.applied
    started = await _started_at(test_engine, job)
    assert started is not None
    assert await update_job_status(tmp_path / str(job), "running", allowed_from=("running",))
    assert await _started_at(test_engine, job) == started


async def test_a_refused_status_write_keeps_the_label(
    make_job: MakeJob, test_engine: AsyncEngine
) -> None:
    """The label goes only with a status change that applies."""
    job = await make_job(JobStatus.RUNNING)
    await _set_label(test_engine, job, "Running PCA")
    result = await set_job_status(
        str(job), JobStatus.FAILED, allowed_from=JobManager.WAITING_STATUSES
    )
    assert not result.applied
    assert (await _label(test_engine, job))[0] == "Running PCA"


async def test_a_resumed_job_shows_no_label_from_before_its_pause(
    owned_job: OwnJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """The job page shows the label while a job runs, so a resumed job must not
    show what the agent was doing before the pause."""
    job_id, owner_id = await owned_job(JobStatus.RUNNING)
    await _set_label(test_engine, job_id, "Writing iteration summary")
    job_dir = tmp_path / str(job_id)
    job_dir.mkdir()
    assert await update_job_status(job_dir, "awaiting_feedback", allowed_from=("running",))
    with (
        patch.object(feedback, "ui"),
        patch.object(
            feedback,
            "current_job_access",
            AsyncMock(return_value=JobAccess(is_owner=True, can_edit=True)),
        ),
    ):
        await feedback._submit_feedback_and_continue(
            job_dir, str(job_id), str(owner_id), 1, "try the other assay"
        )
    assert await _status(test_engine, job_id) == "running"
    assert await _label(test_engine, job_id) == (None, None)


async def test_a_regenerated_report_shows_no_label_from_the_original_run(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A regeneration runs a completed job again, which must not bring back the
    label the original run ended with."""
    job = await make_job(JobStatus.GENERATING_REPORT)
    await _set_label(test_engine, job, "Writing the final report")
    await _persist_final_status(tmp_path / str(job), _ReportOutcome(success=True, error=""))
    result = await set_job_status(
        str(job), JobStatus.GENERATING_REPORT, allowed_from={JobStatus.COMPLETED}
    )
    assert result.applied
    assert await _label(test_engine, job) == (None, None)


async def test_startup_recovery_clears_the_labels_of_the_jobs_it_cancels(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    running = await make_job(JobStatus.RUNNING)
    paused = await make_job(JobStatus.AWAITING_FEEDBACK)
    for job in (running, paused):
        await _set_label(test_engine, job, "Running PCA")
    manager = await _manager(tmp_path, test_engine, max_concurrent=5)
    with patch.object(manager, "_run_job"):
        await asyncio.to_thread(manager.recover_after_restart)
    for job in (running, paused):
        assert await _status(test_engine, job) == "cancelled"
        assert await _label(test_engine, job) == (None, None)


# ─── the report runs as generating_report (plans/next-prs.md, N12) ────────


async def test_a_report_phase_moves_the_job_to_generating_report(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    """The page then says a report is being written, and the label of the last
    iteration goes."""
    job = await make_job(JobStatus.RUNNING)
    await _set_label(test_engine, job, "Writing iteration summary")
    await _begin_report_phase(tmp_path / str(job))
    assert await _status(test_engine, job) == "generating_report"
    assert await _label(test_engine, job) == (None, None)


async def test_a_report_phase_does_not_start_for_a_job_that_stopped_running(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    job = await make_job(JobStatus.CANCELLED)
    with pytest.raises(_DiscoveryCancelledError):
        await _begin_report_phase(tmp_path / str(job))
    assert await _status(test_engine, job) == "cancelled"


@pytest.mark.parametrize(
    ("outcome", "ending"),
    [
        (_ReportOutcome(success=True, error=""), "completed"),
        (_ReportOutcome(success=False, error="no report"), "failed"),
    ],
)
async def test_a_finished_report_ends_the_job(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    outcome: _ReportOutcome,
    ending: str,
) -> None:
    job = await make_job(JobStatus.GENERATING_REPORT)
    await _persist_final_status(tmp_path / str(job), outcome)
    assert await _status(test_engine, job) == ending


async def test_a_report_job_can_be_cancelled(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    manager = await _manager(tmp_path, test_engine)
    job = await make_job(JobStatus.GENERATING_REPORT)
    manager._running_jobs[str(job)] = MagicMock()
    with patch.object(manager, "_start_next_queued_job"):
        await manager.cancel_job(str(job))
    assert await _status(test_engine, job) == "cancelled"


async def test_a_report_job_whose_container_crashed_is_failed(
    make_job: MakeJob, test_engine: AsyncEngine
) -> None:
    """The worker's crash and timeout writes reach a job writing its report."""
    job = await make_job(JobStatus.GENERATING_REPORT)
    result = await set_job_status(
        str(job),
        JobStatus.FAILED,
        allowed_from=JobManager.STARTED_STATUSES,
        error_message="Job timed out",
    )
    assert result.applied
    assert await _ending(test_engine, job) == ("failed", "Job timed out")


async def test_a_job_writing_its_report_cannot_be_deleted(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    job = await make_job(JobStatus.GENERATING_REPORT)
    with pytest.raises(ValueError, match="Cannot delete"):
        await (await _manager(tmp_path, test_engine)).delete_job(str(job))
    assert await _status(test_engine, job) == "generating_report"


def _report_runtime(job_id: UUID) -> dict[str, object]:
    return {
        "job_id": str(job_id),
        "research_question": "Question?",
        "max_iterations": 2,
        "use_hypotheses": False,
        "investigation_mode": "autonomous",
        "data_files": [],
    }


def _report_executor() -> MagicMock:
    executor = MagicMock()
    executor.shutdown = AsyncMock()
    executor.prepare_job_workspace = AsyncMock()
    executor.warm_model_profile = AsyncMock()
    return executor


def _report_phase(error: Exception | None) -> Callable[..., Awaitable[_ReportOutcome]]:
    """The report phase's own status write, then a written report or ``error``."""

    async def phase(*, job_dir: Path, **_: object) -> _ReportOutcome:
        await _begin_report_phase(job_dir)
        if error is not None:
            raise error
        return _ReportOutcome(success=True, error="")

    return phase


@contextlib.contextmanager
def _report_run(job: UUID, error: Exception | None) -> Iterator[None]:
    with (
        patch(
            "openscientist.orchestrator.discovery._load_runtime_context",
            new_callable=AsyncMock,
            return_value=_report_runtime(job),
        ),
        patch(
            "openscientist.orchestrator.discovery._build_agent_executor",
            return_value=_report_executor(),
        ),
        patch(
            "openscientist.orchestrator.discovery._run_primary_discovery_loop",
            new_callable=AsyncMock,
        ),
        patch(
            "openscientist.orchestrator.discovery._run_report_generation_phase",
            side_effect=_report_phase(error),
        ),
        patch("openscientist.orchestrator.discovery._finalize_executor", new_callable=AsyncMock),
    ):
        yield


@pytest.mark.parametrize("run", [run_discovery_async, regenerate_report_async])
async def test_a_report_that_crashes_fails_the_job(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    run: Callable[[Path], Awaitable[dict[str, object]]],
) -> None:
    """A crash while the report is written ends the job, rather than leaving it
    in generating_report until the next restart."""
    job = await make_job(
        JobStatus.GENERATING_REPORT if run is regenerate_report_async else JobStatus.RUNNING
    )
    with _report_run(job, RuntimeError("report exploded")):
        result = await run(tmp_path / str(job))
    assert result["status"] == "failed"
    status, error = await _ending(test_engine, job)
    assert status == "failed"
    assert error is not None
    assert error.startswith(
        "RuntimeError: report exploded (raised in phase at test_job_status_transitions.py:"
    )
    assert await _phase(test_engine, job) == "report"


async def test_a_regeneration_that_fails_before_its_report_phase_is_a_report_failure(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    job = await make_job(JobStatus.GENERATING_REPORT)
    with (
        _report_run(job, None),
        patch(
            "openscientist.orchestrator.discovery._run_report_generation_phase",
            side_effect=RuntimeError("no session"),
        ),
    ):
        result = await regenerate_report_async(tmp_path / str(job))
    assert result["status"] == "failed"
    status, error = await _ending(test_engine, job)
    assert status == "failed"
    assert error is not None
    assert error.startswith("RuntimeError: no session (raised in ")
    assert await _phase(test_engine, job) == "report"


@pytest.mark.parametrize("run", [run_discovery_async, regenerate_report_async])
async def test_a_written_report_completes_the_job(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    run: Callable[[Path], Awaitable[dict[str, object]]],
) -> None:
    job = await make_job(
        JobStatus.GENERATING_REPORT if run is regenerate_report_async else JobStatus.RUNNING
    )
    with _report_run(job, None):
        result = await run(tmp_path / str(job))
    assert result["status"] == "completed"
    assert await _status(test_engine, job) == "completed"


async def test_a_regeneration_cancelled_before_its_report_reports_cancelled(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    job = await make_job(JobStatus.GENERATING_REPORT)

    async def cancelled_then_phase(*, job_dir: Path, **_: object) -> _ReportOutcome:
        await set_job_status(str(job), JobStatus.CANCELLED, allowed_from=JobManager.ACTIVE_STATUSES)
        return await _report_phase(None)(job_dir=job_dir)

    with (
        _report_run(job, None),
        patch(
            "openscientist.orchestrator.discovery._run_report_generation_phase",
            side_effect=cancelled_then_phase,
        ),
    ):
        result = await regenerate_report_async(tmp_path / str(job))
    assert result["status"] == "cancelled"
    assert await _status(test_engine, job) == "cancelled"


async def _phase(test_engine: AsyncEngine, job_id: UUID) -> str | None:
    async with test_engine.connect() as conn:
        phase = (
            await conn.execute(text("SELECT failed_phase FROM jobs WHERE id = :id"), {"id": job_id})
        ).scalar_one()
    return None if phase is None else str(phase)


async def _set_phase(test_engine: AsyncEngine, job_id: UUID, phase: str) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET failed_phase = :phase WHERE id = :id"),
            {"phase": phase, "id": job_id},
        )


@pytest.mark.parametrize(
    ("failing_from", "phase"),
    [
        (JobStatus.GENERATING_REPORT, "report"),
        (JobStatus.RUNNING, "iterations"),
        (JobStatus.AWAITING_FEEDBACK, "iterations"),
    ],
)
async def test_a_failure_records_the_phase_the_job_failed_in(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    failing_from: JobStatus,
    phase: str,
) -> None:
    job = await make_job(failing_from)
    assert await update_job_status(
        tmp_path / str(job), "failed", error_message="boom", allowed_from=(failing_from.value,)
    )
    assert await _phase(test_engine, job) == phase


async def test_a_job_that_runs_again_after_a_failure_drops_its_phase_and_error(
    make_job: MakeJob, test_engine: AsyncEngine
) -> None:
    job = await make_job(JobStatus.FAILED, error="Report generation failed: stalled")
    await _set_phase(test_engine, job, "report")
    await set_job_status(str(job), JobStatus.RUNNING, allowed_from={JobStatus.FAILED})
    assert await _ending(test_engine, job) == ("running", None)
    assert await _phase(test_engine, job) is None


async def test_a_job_that_failed_writing_its_report_can_regenerate_it(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    job = await make_job(JobStatus.FAILED, error="Report generation failed: stalled")
    await _set_phase(test_engine, job, "report")
    manager = await _manager(tmp_path, test_engine)
    with patch("openscientist.job_manager.threading.Thread") as thread:
        await manager.regenerate_report(str(job))
    assert thread.call_args.kwargs["kwargs"] == {"run_mode": "report_only"}


async def test_a_job_that_failed_during_its_iterations_cannot_regenerate_a_report(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    job = await make_job(JobStatus.FAILED, error="Agent container exited with code 1")
    await _set_phase(test_engine, job, "iterations")
    manager = await _manager(tmp_path, test_engine)
    with (
        patch("openscientist.job_manager.threading.Thread") as thread,
        pytest.raises(ValueError, match="no report to regenerate"),
    ):
        await manager.regenerate_report(str(job))
    thread.assert_not_called()


async def test_a_regeneration_that_crashes_leaves_a_completed_job_completed(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    """The earlier report stays the job's result, the crash stays readable,
    and the owner is not told a job they see completed has failed."""
    job = await make_job(JobStatus.COMPLETED)
    manager = await _manager(tmp_path, test_engine)
    with (
        patch.object(manager, "_start_next_queued_job"),
        patch.object(manager, "_send_status_notification") as told,
    ):
        await asyncio.to_thread(manager._run_job_in_container, str(job), run_mode="report_only")
    runner.launch.assert_called_once()
    assert JobStatus.FAILED not in [call.args[1] for call in told.call_args_list]
    status, error = await _ending(test_engine, job)
    assert status == "completed"
    assert "exited with code 1" in (error or "")
    assert await _phase(test_engine, job) is None


async def test_a_regeneration_that_crashes_leaves_a_report_failure_regenerable(
    make_job: MakeJob, test_engine: AsyncEngine, tmp_path: Path, runner: MagicMock
) -> None:
    """A crash before the container reaches the report step is still a report failure."""
    job = await make_job(JobStatus.FAILED, error="Report generation failed: stalled")
    await _set_phase(test_engine, job, "report")
    manager = await _manager(tmp_path, test_engine)
    with patch.object(manager, "_start_next_queued_job"):
        await asyncio.to_thread(manager._run_job_in_container, str(job), run_mode="report_only")
    runner.launch.assert_called_once()
    assert await _status(test_engine, job) == "failed"
    assert await _phase(test_engine, job) == "report"


@pytest.mark.parametrize("ended", [JobStatus.COMPLETED, JobStatus.FAILED])
async def test_a_report_regeneration_writes_the_report_so_a_stop_is_refused(
    make_job: MakeJob,
    test_engine: AsyncEngine,
    tmp_path: Path,
    runner: MagicMock,
    ended: JobStatus,
) -> None:
    """The regeneration never iterates, so a stop asked while its container
    starts would be accepted and never read. The start takes a slot like a
    run does, clearing the error of the report that failed before."""
    from openscientist.async_tasks import run_sync
    from openscientist.job.repository import get_job

    job = await make_job(ended, error="Report generation failed: stalled")
    if ended is JobStatus.FAILED:
        await _set_phase(test_engine, job, "report")
    manager = await _manager(tmp_path, test_engine)
    starts: list[tuple[str, str | None, bool]] = []
    refusals: list[str] = []

    def launch(job_id: str, job_dir: Path, **_: object) -> None:
        row = run_sync(get_job(job_id))
        assert row is not None
        starts.append((row.status, row.error_message, row.started_at is not None))
        try:
            run_sync(manager.finish_early(job_id, STOPPED_BY_USER))
        except ValueError as refusal:
            refusals.append(str(refusal))

    runner.launch.side_effect = launch
    with patch.object(manager, "_start_next_queued_job"):
        await asyncio.to_thread(manager._run_job_in_container, str(job), run_mode="report_only")
    assert starts == [("generating_report", None, True)]
    assert refusals == ["This job is already writing its report."]
