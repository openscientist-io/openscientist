"""The admin Usage tab's histograms, binned from one read of the usage window."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import median

from openscientist.admin.usage import (
    CODE_SECONDS_EDGES,
    LLM_SECONDS_EDGES,
    Usage,
    UsageJob,
    counted,
    format_span,
    percentile,
    slot_occupancy,
)
from openscientist.admin_settings import AdminSettingsValues

WAIT_SECONDS_EDGES: tuple[float, ...] = (0, 60, 300, 900, 1800, 3600, 7200, 14400, 28800)
RUN_SECONDS_EDGES: tuple[float, ...] = (0, 300, 900, 1800, 3600, 7200, 14400, 28800)
_UNCAPPED_COST_EDGES: tuple[float, ...] = (0, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 50)
_COST_BINS = 10
_OUTCOMES = ("completed", "failed", "cancelled")


@dataclass(frozen=True)
class Histogram:
    """One chart: bar counts per category, one series per group."""

    key: str
    title: str
    note: str
    x_name: str
    y_name: str
    categories: list[str]
    series: dict[str, list[float]]
    stacked: bool = True


def usage_histograms(usage: Usage, admin: AdminSettingsValues) -> list[Histogram]:
    """Every Usage tab histogram, in the order the tab shows them."""
    ended = [
        job
        for job in usage.jobs
        if job.started_at is not None and job.ended_at is not None and job.ended_at >= usage.since
    ]
    return [
        _queue_wait(usage),
        _occupancy(usage, admin),
        _run_duration(ended, admin),
        _cost(ended, admin),
        _iterations(ended, admin),
        _cancel_delay(usage),
        _llm_latency(usage),
        _code_runs(usage, admin),
    ]


def _queue_wait(usage: Usage) -> Histogram:
    waits: dict[str, list[float]] = defaultdict(list)
    for job in usage.jobs:
        start = job.first_start
        if start is not None and start >= usage.since:
            waits[job.owner].append((start - job.created_at).total_seconds())
    every = [wait for owner_waits in waits.values() for wait in owner_waits]
    note = (
        f"Median {format_span(median(every))}, p90 {format_span(percentile(every, 0.9))} "
        f"over {counted(len(every), 'job')} from {counted(len(waits), 'user')}"
        if every
        else "No job started in the window"
    )
    return Histogram(
        key="queue_wait",
        title="Queue wait per user",
        note=note,
        x_name="Submission to start",
        y_name="Jobs",
        categories=time_labels(WAIT_SECONDS_EDGES),
        series={owner: _bin(values, WAIT_SECONDS_EDGES) for owner, values in waits.items()},
    )


def _occupancy(usage: Usage, admin: AdminSettingsValues) -> Histogram:
    shares = slot_occupancy(usage)
    slots = admin.max_concurrent_jobs
    top = max(slots, max(shares, default=0))
    full = sum(share for busy, share in shares.items() if busy >= slots)
    return Histogram(
        key="occupancy",
        title="Slot occupancy",
        note=f"Max concurrent jobs {slots}, all slots busy {round(full * 100)}% of the time",
        x_name="Busy slots",
        y_name="% of window",
        categories=[str(busy) for busy in range(top + 1)],
        series={"Time": [round(shares.get(busy, 0.0) * 100, 1) for busy in range(top + 1)]},
    )


def _run_duration(ended: Sequence[UsageJob], admin: AdminSettingsValues) -> Histogram:
    durations: dict[str, list[float]] = {outcome: [] for outcome in _OUTCOMES}
    for job in ended:
        if job.started_at is not None and job.ended_at is not None and job.status in durations:
            durations[job.status].append((job.ended_at - job.started_at).total_seconds())
    return Histogram(
        key="run_duration",
        title="Run duration by outcome",
        note=f"Agent timeout {format_span(admin.agent_timeout_seconds)}",
        x_name="Start to end",
        y_name="Runs",
        categories=time_labels(RUN_SECONDS_EDGES),
        series={
            outcome.capitalize(): _bin(values, RUN_SECONDS_EDGES)
            for outcome, values in durations.items()
        },
    )


def _cost(ended: Sequence[UsageJob], admin: AdminSettingsValues) -> Histogram:
    limit = admin.max_job_cost_usd
    if limit is None:
        edges = _UNCAPPED_COST_EDGES
        note = "No job cost limit"
    else:
        edges = tuple(limit * step / _COST_BINS for step in range(_COST_BINS + 1))
        note = f"Job cost limit ${limit:.2f}, the last bar at or over it"
    costs = [job.cost_usd for job in ended]
    if costs:
        note += f", median ${median(costs):.2f}"
    return Histogram(
        key="cost",
        title="Cost per job",
        note=note,
        x_name="Spend",
        y_name="Jobs",
        categories=[
            *(f"${low:.2f}-{high:.2f}" for low, high in zip(edges, edges[1:], strict=False)),
            f"${edges[-1]:.2f}+",
        ],
        series={"Jobs": _bin(costs, edges)},
    )


def _iterations(ended: Sequence[UsageJob], admin: AdminSettingsValues) -> Histogram:
    top = max([admin.max_iterations, *(job.current_iteration for job in ended)])
    counts = {outcome: [0.0] * (top + 1) for outcome in _OUTCOMES}
    for job in ended:
        if job.status in counts:
            counts[job.status][max(job.current_iteration, 0)] += 1
    return Histogram(
        key="iterations",
        title="Iterations reached",
        note=f"Max iterations per job {admin.max_iterations}",
        x_name="Iterations",
        y_name="Jobs",
        categories=[str(count) for count in range(top + 1)],
        series={outcome.capitalize(): values for outcome, values in counts.items()},
    )


def _cancel_delay(usage: Usage) -> Histogram:
    delays: dict[str, list[float]] = defaultdict(list)
    for job in usage.jobs:
        if job.cancelled_before_start and job.ended_at is not None:
            delays[job.owner].append((job.ended_at - job.created_at).total_seconds())
    total = sum(len(values) for values in delays.values())
    return Histogram(
        key="cancel_delay",
        title="Cancel delay before start",
        note=f"{counted(total, 'queued job')} cancelled by {counted(len(delays), 'user')}"
        if total
        else "No queued job was cancelled",
        x_name="Submission to cancel",
        y_name="Jobs",
        categories=time_labels(WAIT_SECONDS_EDGES),
        series={owner: _bin(values, WAIT_SECONDS_EDGES) for owner, values in delays.items()},
    )


def _llm_latency(usage: Usage) -> Histogram:
    calls = sum(usage.llm_buckets["duration"])
    return Histogram(
        key="llm_latency",
        title="LLM latency",
        note=f"{counted(calls, 'model call')} through the proxy",
        x_name="Seconds",
        y_name="Calls",
        categories=bucket_labels(LLM_SECONDS_EDGES, "s"),
        series={
            "First event": [float(count) for count in usage.llm_buckets["first_event"]],
            "Whole call": [float(count) for count in usage.llm_buckets["duration"]],
            "Longest stall": [float(count) for count in usage.llm_buckets["longest_gap"]],
        },
        stacked=False,
    )


def _code_runs(usage: Usage, admin: AdminSettingsValues) -> Histogram:
    return Histogram(
        key="code_runs",
        title="Executor run time",
        note=(
            f"Executor timeout {admin.executor_timeout_seconds} s, hit by "
            f"{usage.code_timeouts} of {counted(usage.code_runs, 'run')}"
        ),
        x_name="Seconds",
        y_name="Runs",
        categories=bucket_labels(CODE_SECONDS_EDGES, "s"),
        series={
            "Succeeded": [float(count) for count in usage.code_buckets[True]],
            "Failed": [float(count) for count in usage.code_buckets[False]],
        },
    )


def _bin(values: Iterable[float], edges: Sequence[float]) -> list[float]:
    """Counts per bucket of ``edges``, the last bucket open ended."""
    counts = [0.0] * len(edges)
    for value in values:
        counts[max(bisect_right(edges, value) - 1, 0)] += 1
    return counts


def time_labels(edges: Sequence[float]) -> list[str]:
    """Bucket labels for edges in seconds, in minutes up to an hour and hours above."""
    labels = []
    for low, high in zip(edges, edges[1:], strict=False):
        scale, unit = (60, "min") if high <= 3600 else (3600, "h")
        labels.append(f"{low / scale:g}-{high / scale:g} {unit}")
    scale, unit = (60, "min") if edges[-1] < 3600 else (3600, "h")
    return [*labels, f"{edges[-1] / scale:g} {unit}+"]


def bucket_labels(edges: Sequence[float], unit: str) -> list[str]:
    """One label per bucket, the last one open ended."""
    labels = [
        f"{_number(low)}-{_number(high)} {unit}"
        for low, high in zip(edges, edges[1:], strict=False)
    ]
    return [*labels, f"{_number(edges[-1])}+ {unit}"]


def _number(value: float) -> str:
    return f"{value:g}"
