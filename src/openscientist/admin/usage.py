"""Recent job usage, read in one bounded pass for the admin hints and histograms."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import Float, String, Subquery, false, func, literal, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from openscientist.database.models import (
    AnalysisLog,
    APIKey,
    CostRecord,
    Job,
    LlmCallTiming,
    User,
)
from openscientist.job.types import JobStatus

_UNENDED = tuple(
    status.value
    for status in (
        JobStatus.PENDING,
        JobStatus.QUEUED,
        JobStatus.RUNNING,
        JobStatus.AWAITING_FEEDBACK,
        JobStatus.GENERATING_REPORT,
    )
)
_HOLDS_SLOT = (
    JobStatus.RUNNING.value,
    JobStatus.AWAITING_FEEDBACK.value,
    JobStatus.GENERATING_REPORT.value,
)

LLM_SECONDS_EDGES: tuple[float, ...] = (0, 1, 2, 5, 10, 30, 60, 120, 300)
CODE_SECONDS_EDGES: tuple[float, ...] = (0, 1, 5, 10, 30, 60, 120, 300, 600)
LLM_MEASURES = ("first_event", "duration", "longest_gap")


@dataclass(frozen=True)
class UsageJob:
    """One job the window saw, with its spend and its first model call."""

    id: UUID
    owner_id: UUID | None
    owner: str
    status: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    first_call_at: datetime | None
    cost_usd: float
    current_iteration: int
    max_iterations: int
    error_message: str | None
    stop_note: str | None
    cancellation_reason: str | None

    @property
    def first_start(self) -> datetime | None:
        """When the job first took a slot. A report regeneration moves
        ``started_at`` on, so an earlier model call wins."""
        starts = [moment for moment in (self.started_at, self.first_call_at) if moment]
        return min(starts) if starts else None

    @property
    def cancelled_before_start(self) -> bool:
        return self.status == JobStatus.CANCELLED.value and self.first_start is None

    @property
    def holds_slot(self) -> bool:
        return self.status in _HOLDS_SLOT


@dataclass(frozen=True)
class Usage:
    """The window's jobs and the binned model calls and code runs of those jobs.

    ``llm_buckets`` maps each of ``LLM_MEASURES`` to counts per
    ``LLM_SECONDS_EDGES`` bucket, and ``code_buckets`` maps succeeded or failed
    to counts per ``CODE_SECONDS_EDGES`` bucket. The last bucket of each is
    open ended."""

    since: datetime
    now: datetime
    jobs: tuple[UsageJob, ...]
    llm_buckets: dict[str, list[int]]
    code_buckets: dict[bool, list[int]]
    code_runs: int
    code_timeouts: int
    api_key_last_used: dict[UUID, datetime]

    @property
    def window(self) -> timedelta:
        return self.now - self.since


def _window_jobs(since: datetime) -> ColumnElement[bool]:
    """Every job that held a slot, waited or ended since ``since``. A job
    started in the window either has not ended or ended in it, so the
    ``ended_at`` index and the status index cover the whole set."""
    return or_(Job.ended_at >= since, Job.status.in_(_UNENDED))


async def load_usage(
    session: AsyncSession, *, now: datetime, window: timedelta, executor_timeout_seconds: int
) -> Usage:
    """The usage of the ``window`` before ``now``. ``executor_timeout_seconds``
    is the run length a failed code run counts as a timeout from."""
    since = now - window
    in_window = _window_jobs(since)
    window_ids = select(Job.id).where(in_window).scalar_subquery()

    costs = (
        select(
            func.min(CostRecord.created_at).label("first_call_at"),
            func.coalesce(func.sum(CostRecord.cost_usd), 0.0).label("cost_usd"),
        )
        .where(CostRecord.job_id == Job.id)
        .lateral("costs")
    )
    job_rows = await session.execute(
        select(
            Job.id,
            Job.owner_id,
            User.email,
            User.name,
            Job.status,
            Job.created_at,
            Job.started_at,
            Job.ended_at,
            costs.c.first_call_at,
            costs.c.cost_usd,
            Job.current_iteration,
            Job.max_iterations,
            Job.error_message,
            Job.stop_note,
            Job.cancellation_reason,
        )
        .outerjoin(User, User.id == Job.owner_id)
        .join(costs, true())
        .where(in_window)
        .order_by(Job.created_at)
    )
    jobs = tuple(
        UsageJob(
            id=row.id,
            owner_id=row.owner_id,
            owner=row.email or row.name or "Unknown",
            status=row.status,
            created_at=row.created_at,
            started_at=row.started_at,
            ended_at=row.ended_at,
            first_call_at=row.first_call_at,
            cost_usd=float(row.cost_usd),
            current_iteration=row.current_iteration,
            max_iterations=row.max_iterations,
            error_message=row.error_message,
            stop_note=row.stop_note,
            cancellation_reason=row.cancellation_reason,
        )
        for row in job_rows
    )

    calls = (
        select(LlmCallTiming)
        .where(LlmCallTiming.job_id.in_(window_ids), LlmCallTiming.created_at >= since)
        .subquery()
    )
    llm_columns = {
        "first_event": calls.c.first_event_seconds,
        "duration": calls.c.duration_seconds,
        "longest_gap": calls.c.longest_event_gap_seconds,
    }
    llm_rows = await session.execute(
        union_all(
            *(
                select(
                    literal(measure, String).label("measure"),
                    _bucket(column, LLM_SECONDS_EDGES).label("bucket"),
                    func.count().label("count"),
                )
                .where(column.is_not(None))
                .group_by("bucket")
                for measure, column in llm_columns.items()
            )
        )
    )
    llm_buckets = {measure: [0] * len(LLM_SECONDS_EDGES) for measure in LLM_MEASURES}
    for measure, bucket, count in llm_rows.tuples():
        llm_buckets[measure][_index(bucket, LLM_SECONDS_EDGES)] += count

    runs = _code_runs(window_ids, since)
    code_rows = await session.execute(
        select(
            runs.c.success,
            _bucket(runs.c.duration_seconds, CODE_SECONDS_EDGES).label("bucket"),
            func.count(),
        ).group_by(runs.c.success, "bucket")
    )
    code_buckets = {succeeded: [0] * len(CODE_SECONDS_EDGES) for succeeded in (True, False)}
    for succeeded, bucket, count in code_rows.tuples():
        code_buckets[bool(succeeded)][_index(bucket, CODE_SECONDS_EDGES)] += count
    timed_out = (runs.c.success.is_(false())) & (
        runs.c.duration_seconds == executor_timeout_seconds
    )
    code_runs, code_timeouts = (
        await session.execute(
            select(func.count(), func.count().filter(timed_out)).select_from(runs)
        )
    ).one()

    cancelling_owners = {
        job.owner_id for job in jobs if job.cancelled_before_start and job.owner_id is not None
    }
    api_key_last_used: dict[UUID, datetime] = {}
    if cancelling_owners:
        key_rows = await session.execute(
            select(APIKey.user_id, func.max(APIKey.last_used_at))
            .where(APIKey.user_id.in_(cancelling_owners), APIKey.last_used_at >= since)
            .group_by(APIKey.user_id)
        )
        api_key_last_used = {user: used for user, used in key_rows.tuples() if used is not None}
    return Usage(
        since=since,
        now=now,
        jobs=jobs,
        llm_buckets=llm_buckets,
        code_buckets=code_buckets,
        code_runs=code_runs,
        code_timeouts=code_timeouts,
        api_key_last_used=api_key_last_used,
    )


def _code_runs(window_ids: ColumnElement[UUID], since: datetime) -> Subquery:
    return (
        select(AnalysisLog.success, AnalysisLog.duration_seconds)
        .where(
            AnalysisLog.job_id.in_(window_ids),
            AnalysisLog.action_type == "execute_code",
            AnalysisLog.duration_seconds.is_not(None),
            AnalysisLog.created_at >= since,
        )
        .subquery()
    )


def _bucket(column: ColumnElement[float], edges: Sequence[float]) -> ColumnElement[int]:
    return func.width_bucket(column, array([float(edge) for edge in edges], type_=Float))


def _index(bucket: int, edges: Sequence[float]) -> int:
    """The list index of a ``width_bucket`` result. A negative value lands in
    bucket 0, which joins the first bucket."""
    return min(max(bucket, 1), len(edges)) - 1


def busy_spans(usage: Usage) -> list[tuple[datetime, datetime, int]]:
    """The window cut where the count of busy slots changes, each piece with
    its count."""
    events: list[tuple[datetime, int]] = []
    for job in usage.jobs:
        if job.started_at is None:
            continue
        start = max(job.started_at, usage.since)
        end = min(job.ended_at or usage.now, usage.now)
        if end > start:
            events += [(start, 1), (end, -1)]
    events.sort()
    spans: list[tuple[datetime, datetime, int]] = []
    busy, moment = 0, usage.since
    for when, change in [*events, (usage.now, 0)]:
        if when > moment:
            spans.append((moment, when, busy))
        busy, moment = busy + change, when
    return spans


def slot_occupancy(usage: Usage) -> dict[int, float]:
    """The share of the window spent with each count of busy slots."""
    total = usage.window.total_seconds()
    spent: dict[int, float] = defaultdict(float)
    for start, end, busy in busy_spans(usage):
        spent[busy] += (end - start).total_seconds()
    return {count: seconds / total for count, seconds in sorted(spent.items())}


def percentile(values: Sequence[float], share: float) -> float:
    """The nearest-rank percentile of non-empty ``values``."""
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)), 1) - 1]


def format_span(seconds: float) -> str:
    """A duration as 45 s, 61 min, 2h40m or 3d4h."""
    if seconds < 90:
        return f"{round(seconds)} s"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h{minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours}h"


def counted(count: int, noun: str) -> str:
    """``count`` and ``noun``, plural unless the count is one, as 1 job or 3 jobs."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
