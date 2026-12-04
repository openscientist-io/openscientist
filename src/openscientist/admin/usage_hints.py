"""Advisory hints for the admin settings, drawn from how the instance was used.

A hint names a setting, the numbers that triggered it and the change it
suggests. Nothing here changes a setting."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.usage import (
    Usage,
    UsageJob,
    busy_spans,
    counted,
    format_span,
    load_usage,
    percentile,
    slot_occupancy,
)
from openscientist.admin_settings import AdminSettingsValues
from openscientist.budget import JOB_COST_LIMIT_REACHED
from openscientist.job.types import AGENT_TIMEOUT_PREFIX
from openscientist.settings import get_settings


@dataclass(frozen=True)
class HintThresholds:
    """Every number a hint fires on.

    ``long_wait`` is the median time a user's jobs waited with every slot busy
    at which the user counts as waiting. Capacity is short when
    ``waiting_users`` users wait, or when slots are full for ``full_share`` of
    the window while anyone waits and the slots went to more than one user.
    Slots count as idle below ``idle_busy_share`` of slot time once
    ``idle_min_started`` jobs started. ``memory_reserve_mib`` stays free for
    everything but jobs. A user with ``early_cancels`` jobs cancelled before
    they started gets a hint, which calls the delay fixed when its p10 to p90
    spread is within ``fixed_delay_spread`` of the median or within
    ``fixed_delay_slack``. A limit that ended ``limit_hits`` runs and
    ``limit_share`` of them gets a hint, and so does an executor timeout hit
    ``code_timeouts`` times and by ``code_timeout_share`` of code runs."""

    long_wait: timedelta = timedelta(minutes=30)
    waiting_users: int = 2
    full_share: float = 0.8
    idle_busy_share: float = 0.2
    idle_min_started: int = 3
    memory_reserve_mib: int = 2048
    early_cancels: int = 5
    fixed_delay_spread: float = 0.1
    fixed_delay_slack: timedelta = timedelta(minutes=2)
    limit_hits: int = 2
    limit_share: float = 0.1
    code_timeouts: int = 5
    code_timeout_share: float = 0.05


THRESHOLDS = HintThresholds()


@dataclass(frozen=True)
class Hint:
    """Advice for one admin setting, with the numbers behind it."""

    setting: str
    evidence: str
    advice: str


def available_memory_mib(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """The host's MemAvailable in MiB, or None where the kernel does not report it."""
    try:
        lines = meminfo.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return None


async def load_hints(
    session: AsyncSession, admin: AdminSettingsValues, now: datetime
) -> list[Hint]:
    """The hints for the scheduler window before ``now``."""
    usage = await load_usage(
        session,
        now=now,
        window=timedelta(hours=admin.scheduler_window_hours),
        executor_timeout_seconds=admin.executor_timeout_seconds,
    )
    return usage_hints(
        usage,
        admin,
        memory_mib=available_memory_mib(),
        executors_per_job=get_settings().container.executor_max_concurrent_per_job,
    )


def usage_hints(
    usage: Usage,
    admin: AdminSettingsValues,
    *,
    memory_mib: int | None,
    executors_per_job: int,
    limits: HintThresholds = THRESHOLDS,
) -> list[Hint]:
    """Every hint the usage supports, none when no signal is clear."""
    ended = [
        job
        for job in usage.jobs
        if job.first_start is not None and job.ended_at is not None and job.ended_at >= usage.since
    ]
    return [
        *_capacity(usage, admin, memory_mib, executors_per_job, limits),
        *_early_cancels(usage, limits),
        *_cost_limit(usage, admin, ended, limits),
        *_agent_timeout(usage, admin, ended, limits),
        *_executor_timeout(usage, admin, limits),
    ]


def _capacity(
    usage: Usage,
    admin: AdminSettingsValues,
    memory_mib: int | None,
    executors_per_job: int,
    limits: HintThresholds,
) -> list[Hint]:
    slots = admin.max_concurrent_jobs
    if slots < 1:
        return []
    full_spans = [(start, end) for start, end, busy in busy_spans(usage) if busy >= slots]
    waits: dict[UUID | None, list[float]] = defaultdict(list)
    for job in usage.jobs:
        start = job.first_start
        if start is not None and start >= usage.since:
            waits[job.owner_id].append(_blocked_seconds(job.created_at, start, full_spans))
    waiting = [
        owner_waits
        for owner_waits in waits.values()
        if median(owner_waits) >= limits.long_wait.total_seconds()
    ]
    occupancy = slot_occupancy(usage)
    full = sum(share for busy, share in occupancy.items() if busy >= slots)
    window = _window(usage)

    shared = len(waits) > 1
    if len(waiting) >= limits.waiting_users or (full >= limits.full_share and waiting and shared):
        waited = [wait for owner_waits in waiting for wait in owner_waits]
        evidence = (
            f"{counted(len(waiting), 'user')} waited a median of {format_span(median(waited))} "
            f"(p90 {format_span(percentile(waited, 0.9))}) with every slot busy before "
            f"{counted(len(waited), 'job')} started over {window}, "
            f"and slots were full {_share(full)} of the time."
        )
        running = sum(job.holds_slot for job in usage.jobs)
        advice = _raise_advice(slots + 1, running, admin, memory_mib, executors_per_job, limits)
        return [Hint("max_concurrent_jobs", evidence, advice)]

    started = sum(len(owner_waits) for owner_waits in waits.values())
    busy_share = sum(min(busy, slots) * share for busy, share in occupancy.items()) / slots
    peak = max(occupancy, default=0)
    if (
        slots > 1
        and started >= limits.idle_min_started
        and busy_share < limits.idle_busy_share
        and peak < slots
    ):
        evidence = (
            f"At most {peak} of {slots} slots were busy at once over {window}, "
            f"and slots were busy {_share(busy_share)} of the time."
        )
        advice = f"Lower it to {max(peak, 1)} to cap the memory jobs may take at once."
        return [Hint("max_concurrent_jobs", evidence, advice)]
    return []


def _blocked_seconds(
    created: datetime, started: datetime, full_spans: Sequence[tuple[datetime, datetime]]
) -> float:
    """How long a job waited between ``created`` and ``started`` while every
    slot was busy. A wait held by anything else, a budget limit or a paused
    scheduler, would not end sooner with more slots."""
    return sum(
        (min(end, started) - max(start, created)).total_seconds()
        for start, end in full_spans
        if start < started and end > created
    )


def _raise_advice(
    target: int,
    running: int,
    admin: AdminSettingsValues,
    memory_mib: int | None,
    executors_per_job: int,
    limits: HintThresholds,
) -> str:
    per_job = admin.agent_memory_mib + executors_per_job * admin.executor_memory_mib
    each = (
        f"{_gib(per_job)} ({admin.agent_memory_mib} MiB agent plus "
        f"{executors_per_job} executors at {admin.executor_memory_mib} MiB)"
    )
    if memory_mib is None:
        return (
            f"Raise it to {target} if {target} jobs at {each} each fit in the host's memory, "
            "which could not be read here."
        )
    fits = running + (memory_mib - limits.memory_reserve_mib) // per_job
    if fits < target:
        return (
            f"Memory is the limit. {_gib(memory_mib)} is available with "
            f"{counted(running, 'job')} running, and each further job may take {each}, "
            f"so {target} slots would not fit. Add memory or lower Agent memory before "
            "raising this."
        )
    return (
        f"Raise it to {target}. The {_gib(memory_mib)} available fits up to "
        f"{counted(fits, 'job')} at {each} each."
    )


def _early_cancels(usage: Usage, limits: HintThresholds) -> list[Hint]:
    delays: dict[UUID | None, list[float]] = defaultdict(list)
    owners: dict[UUID | None, str] = {}
    for job in usage.jobs:
        if job.cancelled_before_start and job.ended_at is not None:
            delays[job.owner_id].append((job.ended_at - job.created_at).total_seconds())
            owners[job.owner_id] = job.owner
    hints = []
    for owner, owner_delays in delays.items():
        if len(owner_delays) < limits.early_cancels:
            continue
        typical = median(owner_delays)
        spread = percentile(owner_delays, 0.9) - percentile(owner_delays, 0.1)
        fixed = spread <= max(
            limits.fixed_delay_spread * typical, limits.fixed_delay_slack.total_seconds()
        )
        when = (
            f"each about {format_span(typical)} after submitting it"
            if fixed
            else f"a median of {format_span(typical)} after submitting it"
        )
        evidence = (
            f"{owners[owner]} cancelled {len(owner_delays)} queued jobs before they "
            f"started over {_window(usage)}, {when}."
        )
        key_used = usage.api_key_last_used.get(owner) if owner else None
        if key_used is not None:
            evidence += f" Their API key was last used at {_moment(key_used)}."
        advice = (
            "An API client is probably timing out on queue time. Contact the user "
            "rather than raising capacity."
            if fixed
            else "These jobs never held a slot, so they are no reason to raise capacity. "
            "Ask the user why they cancel."
        )
        hints.append(Hint("max_concurrent_jobs", evidence, advice))
    return hints


def _cost_limit(
    usage: Usage, admin: AdminSettingsValues, ended: list[UsageJob], limits: HintThresholds
) -> list[Hint]:
    if admin.max_job_cost_usd is None:
        return []
    hits = [
        job
        for job in ended
        if any(
            JOB_COST_LIMIT_REACHED in (text or "") for text in (job.stop_note, job.error_message)
        )
    ]
    if not _often(len(hits), len(ended), limits.limit_hits, limits.limit_share):
        return []
    evidence = (
        f"{len(hits)} of {len(ended)} jobs that ended over {_window(usage)} stopped at the "
        f"${admin.max_job_cost_usd:.2f} job cost limit, {_between(hits)}."
    )
    return [
        Hint("max_job_cost_usd", evidence, "Raise it if these jobs should have run to the end.")
    ]


def _agent_timeout(
    usage: Usage, admin: AdminSettingsValues, ended: list[UsageJob], limits: HintThresholds
) -> list[Hint]:
    hits = [job for job in ended if (job.error_message or "").startswith(AGENT_TIMEOUT_PREFIX)]
    if not _often(len(hits), len(ended), limits.limit_hits, limits.limit_share):
        return []
    evidence = (
        f"{len(hits)} of {len(ended)} runs that ended over {_window(usage)} hit the "
        f"{format_span(admin.agent_timeout_seconds)} agent timeout, {_between(hits)}."
    )
    return [
        Hint("agent_timeout_seconds", evidence, "Raise it if these runs were still progressing.")
    ]


def _executor_timeout(
    usage: Usage, admin: AdminSettingsValues, limits: HintThresholds
) -> list[Hint]:
    if not _often(
        usage.code_timeouts, usage.code_runs, limits.code_timeouts, limits.code_timeout_share
    ):
        return []
    evidence = (
        f"{usage.code_timeouts} of {usage.code_runs} code runs over {_window(usage)} hit the "
        f"{admin.executor_timeout_seconds} s executor timeout."
    )
    return [
        Hint("executor_timeout_seconds", evidence, "Raise it if the analyses need longer to run.")
    ]


def _often(hits: int, total: int, least: int, share: float) -> bool:
    return hits >= least and hits >= share * total


def _between(jobs: Sequence[UsageJob]) -> str:
    moments = sorted(job.ended_at for job in jobs if job.ended_at is not None)
    if moments[0] == moments[-1]:
        return f"at {_moment(moments[0])}"
    return f"between {_moment(moments[0])} and {_moment(moments[-1])}"


def _moment(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%d %b %H:%M UTC")


def _window(usage: Usage) -> str:
    return f"the last {usage.window.total_seconds() / 3600:g} h"


def _share(fraction: float) -> str:
    return f"{round(fraction * 100)}%"


def _gib(mib: int) -> str:
    return f"{mib / 1024:.1f} GiB"
