"""A queued job's place in line follows the order the scheduler starts jobs,
on real rows."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, User
from openscientist.job.queue import MIN_WAIT_SAMPLES, SlotHolds, read_queue, rough_wait
from openscientist.job.repository import set_queue_reason
from openscientist.job_manager import JobManager, JobStatus
from openscientist.webapp_components.components.queue import jobs_ahead, queue_explanation
from openscientist.webapp_components.pages.job_detail.queue import admin_standing
from openscientist.webapp_components.pages.queue_panel import queue_rows
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row

_NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def _no_knowledge_state_progress() -> Iterator[None]:
    with patch(
        "openscientist.job_manager._load_progress_from_knowledge_state", return_value=(0, 0)
    ):
        yield


@pytest_asyncio.fixture(autouse=True)
async def admin_settings_row(test_engine: AsyncEngine) -> AsyncGenerator[None, None]:
    await set_admin_settings_row(test_engine, max_concurrent_jobs=1)
    try:
        yield
    finally:
        await reset_admin_settings_row(test_engine)


@dataclass(frozen=True)
class _Users:
    priority: UUID
    heavy: UUID
    light: UUID
    newcomer: UUID


@pytest_asyncio.fixture
async def users(test_engine: AsyncEngine) -> AsyncGenerator[_Users, None]:
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        # Queued rows left by other tests would stand in line too.
        await session.execute(delete(Job).where(Job.status == "queued"))
        rows = {
            name: User(email=f"{name}-{uuid4().hex}@queue.test", name=name.title())
            for name in ("priority", "heavy", "light", "newcomer")
        }
        rows["priority"].is_priority = True
        session.add_all(rows.values())
        await session.commit()
    ids = {name: user.id for name, user in rows.items()}
    yield _Users(**ids)
    async with AsyncSession(test_engine) as session:
        await session.execute(delete(Job).where(Job.owner_id.in_(ids.values())))
        await session.execute(delete(User).where(User.id.in_(ids.values())))
        await session.commit()


async def _job(
    test_engine: AsyncEngine,
    owner: UUID,
    status: JobStatus,
    *,
    created: datetime = _NOW,
    started: datetime | None = None,
    ended: datetime | None = None,
) -> str:
    job = Job(owner_id=owner, research_question="Q?", status=status.value)
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        session.add(job)
        await session.flush()
        await session.execute(
            text(
                "UPDATE jobs SET created_at = :created, started_at = :started, ended_at = :ended"
                " WHERE id = :id"
            ),
            {"created": created, "started": started, "ended": ended, "id": job.id},
        )
        await session.commit()
    return str(job.id)


async def _finished(test_engine: AsyncEngine, owner: UUID, hours: float) -> None:
    await _job(
        test_engine,
        owner,
        JobStatus.COMPLETED,
        created=_NOW - timedelta(hours=hours + 1),
        started=_NOW - timedelta(hours=hours + 0.5),
        ended=_NOW - timedelta(hours=0.5),
    )


@dataclass(frozen=True)
class _Queue:
    heavy_old: str
    light: str
    newcomer: str
    priority: str
    heavy_new: str


@pytest_asyncio.fixture
async def queue(users: _Users, test_engine: AsyncEngine) -> _Queue:
    """Five queued jobs: the priority user ran the most and queued last, the
    heavy user queued first, the light user ran a little and the newcomer not
    at all."""
    await _finished(test_engine, users.priority, 10)
    await _finished(test_engine, users.heavy, 6)
    await _finished(test_engine, users.light, 1)
    return _Queue(
        heavy_old=await _job(
            test_engine, users.heavy, JobStatus.QUEUED, created=_NOW - timedelta(hours=3)
        ),
        light=await _job(
            test_engine, users.light, JobStatus.QUEUED, created=_NOW - timedelta(hours=2)
        ),
        newcomer=await _job(
            test_engine, users.newcomer, JobStatus.QUEUED, created=_NOW - timedelta(hours=1)
        ),
        heavy_new=await _job(
            test_engine, users.heavy, JobStatus.QUEUED, created=_NOW - timedelta(minutes=30)
        ),
        priority=await _job(test_engine, users.priority, JobStatus.QUEUED),
    )


async def test_the_places_in_line_are_the_order_the_scheduler_starts_the_jobs(
    queue: _Queue, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    shown = await read_queue(manager.busy_job_ids())
    places = {entry.job_id: index for index, entry in enumerate(shown.entries, start=1)}
    assert [entry.job_id for entry in shown.entries] == [
        queue.priority,
        queue.newcomer,
        queue.light,
        queue.heavy_old,
        queue.heavy_new,
    ]

    await set_admin_settings_row(test_engine, max_concurrent_jobs=5)
    started: list[str] = []
    with patch.object(manager, "_run_job"):
        for _ in places:
            before = set(manager.busy_job_ids())
            head = (await read_queue(manager.busy_job_ids())).entries[0].job_id
            assert await asyncio.to_thread(manager._start_next_queued_job)
            (picked,) = manager.busy_job_ids() - before
            assert picked == head
            started.append(picked)
    assert started == [entry.job_id for entry in shown.entries]
    assert [places[job_id] for job_id in started] == [1, 2, 3, 4, 5]


async def test_a_standing_counts_the_busy_slots_and_skips_the_started_jobs(
    queue: _Queue, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    with patch.object(manager, "_run_job"):
        assert await asyncio.to_thread(manager._start_next_queued_job)
    state = await read_queue(manager.busy_job_ids())
    assert state.standing(queue.priority) is None
    standing = state.standing(queue.light)
    assert standing is not None
    assert (standing.position, standing.busy, standing.slots) == (2, 1, 1)
    assert queue_explanation(standing, show_costs=True)[:2] == [
        "Waiting for a free slot.",
        "1 job ahead, 1 of 1 slots busy.",
    ]


@pytest.mark.parametrize(
    ("position", "expected"),
    [
        (1, ("Next", "in line")),
        (2, ("1", "job ahead")),
        (6, ("5", "jobs ahead")),
        (7, ("about 5", "jobs ahead")),
        (9, ("about 10", "jobs ahead")),
        (13, ("about 10", "jobs ahead")),
        (14, ("about 15", "jobs ahead")),
        (21, ("about 20", "jobs ahead")),
        (24, ("about 20", "jobs ahead")),
        (26, ("about 30", "jobs ahead")),
    ],
)
def test_jobs_ahead_is_exact_up_to_five_then_rounded(
    position: int, expected: tuple[str, str]
) -> None:
    assert jobs_ahead(position) == expected


async def test_the_admin_view_names_why_each_job_ahead_goes_first(
    queue: _Queue, users: _Users, tmp_path: Path
) -> None:
    state = await read_queue(frozenset())
    standing = state.standing(queue.heavy_new)
    assert standing is not None
    admin = admin_standing(state, standing.position)
    assert admin.owner_email is not None and admin.owner_email.startswith("heavy-")
    assert (admin.is_priority, admin.slot_hours, admin.window_hours) == (False, 6.0, 24)
    assert (admin.ahead_by_priority, admin.ahead_by_hours, admin.ahead_by_age) == (1, 2, 1)
    rows = queue_rows(state)
    assert [(row["position"], row["priority"]) for row in rows[:2]] == [(1, "yes"), (2, "no")]
    assert rows[0]["slot_hours"] == "10.0"
    assert rows[0]["queued"] == state.entries[0].created_at.strftime("%Y-%m-%d %H:%M UTC")
    assert {row["waits_on"] for row in rows} == {"the next pick"}
    head = admin_standing(state, 1)
    assert state.entries[0].job_id == queue.priority
    assert (head.ahead_by_priority, head.ahead_by_hours, head.ahead_by_age) == (0, 0, 0)


async def test_a_budget_held_head_keeps_its_reason_and_holds_the_jobs_behind_it(
    queue: _Queue, test_engine: AsyncEngine
) -> None:
    reason = "Project monthly spend limit of $100.00 reached: the project has spent $120.00."
    await set_queue_reason(queue.priority, reason)
    state = await read_queue(frozenset())
    head = state.entries[0]
    assert head.job_id == queue.priority and head.queue_reason == reason
    standing = state.standing(queue.newcomer)
    assert standing is not None and standing.held_by == reason
    assert standing.wait is None
    assert queue_explanation(standing, show_costs=True)[0] == (
        f"The queue waits on a budget limit. {reason}"
    )
    assert queue_explanation(standing, show_costs=False)[0] == (
        "The queue waits on a budget limit. The project reached its monthly cost limit."
    )
    assert {row["waits_on"] for row in queue_rows(state)} == {reason}


async def test_a_full_queue_estimates_a_wait_from_recent_runs(
    queue: _Queue, users: _Users, test_engine: AsyncEngine
) -> None:
    for _ in range(MIN_WAIT_SAMPLES):
        # The priority user's hours move no one past anyone else.
        await _finished(test_engine, users.priority, 2)
    state = await read_queue(frozenset({"busy-job"}))
    standing = state.standing(queue.light)
    assert standing is not None and standing.position == 3
    assert standing.wait is not None and standing.wait.phrase.startswith("in roughly ")


@pytest.mark.parametrize(
    ("position", "slots", "holds", "expected"),
    [
        (1, 1, SlotHolds(MIN_WAIT_SAMPLES - 1, 600, 1200), None),
        (1, 1, SlotHolds(MIN_WAIT_SAMPLES, 600, 1200), ("within the hour", "under 1 h")),
        (2, 1, SlotHolds(MIN_WAIT_SAMPLES, 1200, 3600), ("within roughly 2 hours", "up to 2 h")),
        (2, 1, SlotHolds(MIN_WAIT_SAMPLES, 3600, 3600), ("in roughly 2 hours", "about 2 h")),
        (
            3,
            1,
            SlotHolds(MIN_WAIT_SAMPLES, 3600, 3 * 3600),
            ("in roughly 3 to 9 hours", "3 to 9 h"),
        ),
        (
            3,
            3,
            SlotHolds(MIN_WAIT_SAMPLES, 3600, 3 * 3600),
            ("in roughly 1 to 3 hours", "1 to 3 h"),
        ),
        (
            5,
            1,
            SlotHolds(MIN_WAIT_SAMPLES, 6 * 3600, 8 * 3600),
            ("in more than a day", "over a day"),
        ),
        (5, 1, SlotHolds(MIN_WAIT_SAMPLES, 3600, 8 * 3600), None),
    ],
)
def test_a_rough_wait_is_a_coarse_range_or_nothing(
    position: int, slots: int, holds: SlotHolds, expected: tuple[str, str] | None
) -> None:
    wait = rough_wait(position, slots, holds)
    assert (None if wait is None else (wait.phrase, wait.figure)) == expected


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_queued_job_that_starts_tells_an_owner_with_notifications_on(
    users: _Users, test_engine: AsyncEngine, tmp_path: Path, enabled: bool
) -> None:
    async with test_engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET ntfy_enabled = :on, ntfy_topic = :topic WHERE id = :id"),
            {"on": enabled, "topic": f"queue-{uuid4().hex[:12]}", "id": users.light},
        )
    job = await _job(test_engine, users.light, JobStatus.QUEUED)
    manager = JobManager(jobs_dir=tmp_path)
    runner = MagicMock()
    runner.get_exit_code.return_value = 1
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.job_manager.time.sleep"),
        patch("openscientist.ntfy.send_notification", new_callable=AsyncMock) as send,
        patch.object(manager, "_start_next_queued_job"),
    ):
        await asyncio.to_thread(manager._run_job_in_container, job)
    titles = [call.kwargs["title"] for call in send.await_args_list]
    assert ("Job Started" in titles) is enabled
