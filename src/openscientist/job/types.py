"""
Shared types for OpenScientist job management.

JobStatus, JobInfo, and JobStatusUpdateResult live here to avoid circular
imports between job/lifecycle.py and job_manager.py.

job_manager.py also re-exports these to preserve a stable import surface.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any


class JobStatus(StrEnum):
    """Job status enum matching database schema."""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_FEEDBACK = "awaiting_feedback"
    GENERATING_REPORT = "generating_report"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobKind(StrEnum):
    """What a job runs."""

    DISCOVERY = "discovery"
    #: The OSAI planner, whose result is a research plan and not a report.
    PLAN = "plan"


class FailedPhase(StrEnum):
    """The phase a failed job failed in."""

    ITERATIONS = "iterations"
    REPORT = "report"


AGENT_TIMEOUT_PREFIX = "Job timed out after"
STOPPED_BY_USER = "Stopped by the user"

FINISH_EARLY_STATUSES = frozenset({JobStatus.RUNNING, JobStatus.AWAITING_FEEDBACK})


def completed_iterations(status: str, iteration: int) -> int:
    """A job running or awaiting feedback is mid-iteration, so one fewer is complete, floored at 0."""
    if status in (JobStatus.RUNNING, JobStatus.AWAITING_FEEDBACK):
        return iteration - 1 if iteration > 1 else 0
    return iteration


@dataclass
class JobStatusUpdateResult:
    """Result of updating job status, includes data needed for notifications.

    ``applied`` is False when the job was not in a status the write may leave.
    """

    applied: bool = False

    ntfy_enabled: bool = False
    ntfy_topic: str | None = None
    owner_id: str | None = None
    job_title: str | None = None
    current_iteration: int = 0


@dataclass
class JobInfo:
    """Job information for API/UI responses."""

    job_id: str
    research_question: str
    status: JobStatus
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    failed_at: str | None = None
    max_iterations: int = 10
    iterations_completed: int = 0
    findings_count: int = 0
    error: str | None = None
    cancellation_reason: str | None = None
    queue_reason: str | None = None
    stop_note: str | None = None
    stop_request: str | None = None
    failed_phase: FailedPhase | None = None
    use_hypotheses: bool = False
    investigation_mode: str = "autonomous"
    owner_id: str | None = None
    short_title: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    is_public: bool = False
    kind: JobKind = JobKind.DISCOVERY
    #: The plan job this job was launched from.
    parent_job_id: str | None = None
    #: The environment the run recorded (``jobs.version_info``): build, harness, container.
    version_info: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @property
    def report_regenerable(self) -> bool:
        """Whether the job's findings are complete, so its report can be written again.
        A plan job writes no report."""
        if self.kind is JobKind.PLAN:
            return False
        return self.status is JobStatus.COMPLETED or (
            self.status is JobStatus.FAILED and self.failed_phase == FailedPhase.REPORT
        )

    @property
    def can_finish_early(self) -> bool:
        """Whether the job may be asked to stop iterating and write its report."""
        return (
            self.kind is JobKind.DISCOVERY
            and self.status in FINISH_EARLY_STATUSES
            and self.stop_request is None
        )

    @classmethod
    def from_db_model(
        cls,
        job: Any,
        iterations_completed: int = 0,
        findings_count: int = 0,
    ) -> JobInfo:
        return cls(
            job_id=str(job.id),
            research_question=job.research_question,
            status=JobStatus(job.status),
            created_at=job.created_at.isoformat(),
            started_at=(
                job.updated_at.isoformat()
                if job.status
                in {
                    JobStatus.RUNNING,
                    JobStatus.AWAITING_FEEDBACK,
                    JobStatus.COMPLETED,
                    JobStatus.FAILED,
                }
                else None
            ),
            completed_at=(
                job.updated_at.isoformat() if job.status == JobStatus.COMPLETED else None
            ),
            failed_at=job.updated_at.isoformat() if job.status == JobStatus.FAILED else None,
            max_iterations=job.max_iterations,
            iterations_completed=iterations_completed,
            findings_count=findings_count,
            error=job.error_message,
            cancellation_reason=job.cancellation_reason,
            use_hypotheses=bool(getattr(job, "use_hypotheses", False)),
            investigation_mode=getattr(job, "investigation_mode", "autonomous"),
            owner_id=str(job.owner_id) if job.owner_id else None,
            short_title=getattr(job, "short_title", None),
            llm_provider=getattr(job, "llm_provider", None),
            llm_model=(job.llm_config or {}).get("model") if hasattr(job, "llm_config") else None,
            version_info=getattr(job, "version_info", None),
            queue_reason=getattr(job, "queue_reason", None),
            stop_note=getattr(job, "stop_note", None),
            stop_request=getattr(job, "stop_request", None),
            failed_phase=(
                FailedPhase(job.failed_phase) if getattr(job, "failed_phase", None) else None
            ),
            is_public=bool(getattr(job, "is_public", False)),
            kind=JobKind(getattr(job, "kind", None) or JobKind.DISCOVERY),
            parent_job_id=(str(job.parent_job_id) if getattr(job, "parent_job_id", None) else None),
        )
