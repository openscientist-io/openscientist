"""Where a queued job stands in the scheduler's order, and a rough wait."""

from __future__ import annotations

import math
from collections.abc import Collection
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property

from openscientist.admin_settings import current_admin_settings
from openscientist.job.repository import QueuedJob, finished_slot_hold_quartiles, queued_jobs

WAIT_LOOKBACK = timedelta(days=14)
#: Fewer finished jobs than this say too little about run times to estimate a wait.
MIN_WAIT_SAMPLES = 10

_HOUR = 3600.0
_DAY = 24 * _HOUR


@dataclass(frozen=True)
class SlotHolds:
    """The slot holds that ended within :data:`WAIT_LOOKBACK`."""

    count: int
    low_quartile_seconds: float
    high_quartile_seconds: float


@dataclass(frozen=True)
class RoughWait:
    """A coarse range of whole hours, ``high_hours`` None once it starts past a day."""

    low_hours: int
    high_hours: int | None

    @property
    def phrase(self) -> str:
        """The range as a sentence ending, such as "in roughly 2 to 5 hours"."""
        low, high = self.low_hours, self.high_hours
        if high is None:
            return "in more than a day"
        if high == 1:
            return "within the hour"
        if low == 0:
            return f"within roughly {high} hours"
        if low == high:
            return f"in roughly {low} hours"
        return f"in roughly {low} to {high} hours"

    @property
    def figure(self) -> str:
        """The range in a few characters, such as "2 to 5 h"."""
        low, high = self.low_hours, self.high_hours
        if high is None:
            return "over a day"
        if high == 1:
            return "under 1 h"
        if low == 0:
            return f"up to {high} h"
        if low == high:
            return f"about {low} h"
        return f"{low} to {high} h"


@dataclass(frozen=True)
class QueueStanding:
    """One queued job's place in the scheduler's order and what holds the queue."""

    position: int
    length: int
    busy: int
    slots: int
    #: The budget limit the head of the queue waits on, which holds every job behind it.
    held_by: str | None
    #: None when no honest guess exists.
    wait: RoughWait | None


def rough_wait(position: int, slots: int, holds: SlotHolds) -> RoughWait | None:
    """When a job ``position`` places down the line might start, if every slot
    frees at the pace of recent runs and nobody moves ahead of it.

    The range spans the lower and upper quartile of recent slot holds, so a
    wide spread of run times shows as a wide range, and a range running past a
    day says too little to show.
    """
    if holds.count < MIN_WAIT_SAMPLES or slots < 1:
        return None
    low = position * holds.low_quartile_seconds / slots
    high = position * holds.high_quartile_seconds / slots
    if high <= _HOUR:
        return RoughWait(0, 1)
    if low >= _DAY:
        return RoughWait(24, None)
    low_hours, high_hours = math.floor(low / _HOUR), math.ceil(high / _HOUR)
    if high_hours > 24:
        return None
    return RoughWait(low_hours, high_hours)


@dataclass(frozen=True)
class QueueState:
    """Every queued job in the scheduler's order, with the slots they wait for."""

    entries: tuple[QueuedJob, ...]
    busy: int
    slots: int
    window_hours: float
    holds: SlotHolds

    @property
    def held_by(self) -> str | None:
        # The scheduler always tries the head first, so a head held by a
        # budget limit holds the whole queue.
        return self.entries[0].queue_reason if self.entries else None

    @cached_property
    def _positions(self) -> dict[str, int]:
        return {entry.job_id: index for index, entry in enumerate(self.entries, start=1)}

    def entry(self, job_id: str) -> QueuedJob | None:
        position = self._positions.get(job_id)
        return None if position is None else self.entries[position - 1]

    def standing(self, job_id: str) -> QueueStanding | None:
        """The job's standing, or None when it is not waiting in the queue."""
        position = self._positions.get(job_id)
        if position is None:
            return None
        held_by = self.held_by
        waits_for_slot = held_by is None and self.busy >= self.slots
        return QueueStanding(
            position=position,
            length=len(self.entries),
            busy=self.busy,
            slots=self.slots,
            held_by=held_by,
            wait=rough_wait(position, self.slots, self.holds) if waits_for_slot else None,
        )


async def read_queue(busy_job_ids: Collection[str]) -> QueueState:
    """The queue as the next pick would see it, ``busy_job_ids`` being the jobs
    the job manager holds a slot for."""
    admin = await current_admin_settings()
    entries = await queued_jobs(timedelta(hours=admin.scheduler_window_hours), busy_job_ids)
    count, low, high = (
        await finished_slot_hold_quartiles(WAIT_LOOKBACK) if entries else (0, 0.0, 0.0)
    )
    return QueueState(
        entries=tuple(entries),
        busy=len(busy_job_ids),
        slots=admin.max_concurrent_jobs,
        window_hours=admin.scheduler_window_hours,
        holds=SlotHolds(count, low, high),
    )
