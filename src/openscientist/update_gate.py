"""The web's side of an update: the queue hold, the wait for quiet and the handover.

A pending update holds the queue, so no job starts that the restart would
cancel. A wait for quiet hands the request to the host updater once no job
runs or writes its report, and once jobs awaiting feedback are gone or the
admin's bound has passed since the wait began.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from openscientist.admin_settings import current_admin_settings
from openscientist.job.repository import count_jobs_by_status
from openscientist.job.types import JobStatus
from openscientist.update_handoff import (
    REQUEST_ACK_SECONDS,
    UpdateFolder,
    UpdateRequest,
    UpdateWaiting,
)

if TYPE_CHECKING:
    from openscientist.job_manager import JobManager

logger = logging.getLogger(__name__)

UPDATE_WATCH_INTERVAL_SECONDS = 30.0


@dataclass(frozen=True)
class StartedJobs:
    """Jobs a restart would cancel: those running or writing their report, and
    those awaiting feedback."""

    busy: int
    awaiting_feedback: int


async def count_started_jobs() -> StartedJobs:
    """The started jobs across every user."""
    counts = await count_jobs_by_status(
        (JobStatus.RUNNING, JobStatus.GENERATING_REPORT, JobStatus.AWAITING_FEEDBACK)
    )
    return StartedJobs(
        busy=counts.get(JobStatus.RUNNING, 0) + counts.get(JobStatus.GENERATING_REPORT, 0),
        awaiting_feedback=counts.get(JobStatus.AWAITING_FEEDBACK, 0),
    )


def _now() -> datetime:
    return datetime.now(UTC)


class UpdateGate:
    """The update folder as the web drives it."""

    def __init__(self, folder: UpdateFolder, clock: Callable[[], datetime] = _now) -> None:
        self.folder = folder
        self._clock = clock
        self.notice: str | None = None

    def held_for(self) -> str | None:
        """The tag a pending update holds the queue for, or None."""
        waiting = self.folder.read_waiting()
        if waiting is not None:
            return waiting.tag
        request = self.folder.read_request()
        if request is None:
            return None
        status = self.folder.read_status()
        if status is not None and status.request_id == request.id and status.finished:
            return None
        return request.tag

    def update_now(self, tag: str, requested_by: str) -> bool:
        """Hand ``tag`` to the updater unless an update is pending; whether it was."""
        if self.folder.read_waiting() is not None:
            return False
        return self._hand_over(tag, requested_by)

    def update_when_quiet(self, tag: str, requested_by: str) -> bool:
        """Wait for quiet to run ``tag`` unless an update is pending; whether it waits."""
        if self.held_for() is not None:
            return False
        return self.folder.create_waiting(UpdateWaiting(tag, requested_by, self._clock()))

    def cancel_wait(self) -> None:
        self.folder.remove_waiting()

    def _hand_over(self, tag: str, requested_by: str) -> bool:
        self.notice = None
        return self.folder.create_request(
            UpdateRequest(uuid4().hex, tag, requested_by, self._clock())
        )

    async def tick(
        self,
        started: Callable[[], Awaitable[StartedJobs]],
        feedback_wait: timedelta,
        *,
        airgapped: bool,
    ) -> bool:
        """Move a pending update one step; whether the queue is released."""
        now = self._clock()
        waiting = self.folder.read_waiting()
        if waiting is not None:
            if airgapped:
                self.folder.remove_waiting()
                return True
            jobs = await started()
            feedback_done = (
                not jobs.awaiting_feedback or now - waiting.requested_at >= feedback_wait
            )
            if jobs.busy == 0 and feedback_done:
                self._hand_over(waiting.tag, waiting.requested_by)
                self.folder.remove_waiting()
            return False

        request = self.folder.read_request()
        if request is None:
            return False
        status = self.folder.read_status()
        if status is not None and status.request_id == request.id:
            if not status.finished:
                return False
            self.folder.remove_request()
            self.notice = None
            return True
        if now - request.requested_at > timedelta(seconds=REQUEST_ACK_SECONDS):
            self.folder.remove_request()
            self.notice = f"The updater did not answer the request to update to {request.tag}."
            return True
        return False


async def run_update_watch(
    manager: JobManager, interval: float = UPDATE_WATCH_INTERVAL_SECONDS
) -> None:
    """Tick the manager's update gate every ``interval`` seconds, starting at
    once so a restart after an update releases the queue it held."""
    while True:
        try:
            settings = await current_admin_settings()
            released = await manager.update_gate.tick(
                count_started_jobs,
                timedelta(hours=settings.update_feedback_wait_hours),
                airgapped=settings.airgapped,
            )
            if released:
                await asyncio.to_thread(manager.start_queued_jobs)
        except Exception as exc:
            logger.warning("Update watch failed: %s", exc)
        await asyncio.sleep(interval)
