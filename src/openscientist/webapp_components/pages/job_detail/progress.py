"""Short, factual progress for a discovery job, using the viewer's existing data."""

from dataclasses import dataclass
from typing import Any

from openscientist.admin_settings import hide_cost_amounts
from openscientist.job.types import FINISH_EARLY_STATUSES, JobInfo, JobStatus
from openscientist.orchestrator.iteration import FEEDBACK_TIMEOUT_SECONDS


@dataclass(frozen=True)
class Progress:
    so_far: str
    doing_now: str
    coming_next: str


def _milestones(job: JobInfo, knowledge: dict[str, Any]) -> str:
    count = job.iterations_completed
    if (job.status in (JobStatus.CANCELLED, JobStatus.FAILED) and not job.report_regenerable) or (
        job.stop_note and count == 1
    ):
        # A stopped run can leave the counter on an unfinished first iteration.
        count = len(knowledge.get("iteration_summaries", []))
    parts = [f"{count} iteration{'s' if count != 1 else ''} complete" if count else "Job submitted"]
    for key, noun in (("findings", "finding"), ("literature", "paper")):
        rows = knowledge.get(key, [])
        if rows:
            latest = rows[-1].get("id")
            reference = f" ({latest})" if latest else ""
            parts.append(f"{len(rows)} {noun}{'s' if len(rows) != 1 else ''}{reference}")
    return " · ".join(parts)


def job_progress(
    job: JobInfo,
    knowledge: dict[str, Any] | None,
    *,
    can_edit: bool,
    show_costs: bool,
    current_iteration: int = 0,
    queue_message: str | None = None,
) -> Progress:
    so_far = _milestones(job, knowledge or {})
    status = job.status
    if status in FINISH_EARLY_STATUSES and job.stop_request:
        return Progress(so_far, "Stop requested.", "Write the report from the work saved so far.")
    if status is JobStatus.PENDING:
        return Progress(so_far, "Waiting to start.", "The next step is not known yet.")
    if status is JobStatus.QUEUED:
        reason = job.queue_reason if show_costs else hide_cost_amounts(job.queue_reason)
        return Progress(
            so_far,
            queue_message or reason or "Waiting in the queue.",
            "Start when the queue allows. The start time is unknown.",
        )
    if status is JobStatus.AWAITING_FEEDBACK:
        action = "Give feedback or continue." if can_edit else "An editor can give feedback."
        return Progress(
            so_far,
            "Paused for feedback.",
            f"{action} The job resumes automatically after {FEEDBACK_TIMEOUT_SECONDS // 60} minutes.",
        )
    if status is JobStatus.RUNNING:
        now = (
            f"Running iteration {current_iteration}."
            if current_iteration
            else "Research is running."
        )
        if current_iteration >= job.max_iterations:
            next_step = "Write the report if this iteration finishes."
        elif job.investigation_mode == "coinvestigate" and job.max_iterations > 1:
            next_step = "Pause for feedback before the next iteration."
        else:
            next_step = "Continue the investigation if another iteration is needed."
        return Progress(so_far, now, next_step)
    if status is JobStatus.GENERATING_REPORT:
        return Progress(so_far, "Writing the report.", "Open Report when it is ready.")
    if status is JobStatus.COMPLETED:
        now = "Research stopped early." if job.stop_note else "Research complete."
        return Progress(so_far, now, "Open Report to review the results.")
    if status is JobStatus.CANCELLED:
        return Progress(so_far, "Job cancelled.", "No further work is scheduled.")
    return Progress(so_far, "Job failed.", "Review the error and the Research Log.")
