"""Progress describes the saved work independently of the last agent message."""

import pytest

from openscientist.job.types import JobInfo, JobStatus
from openscientist.webapp_components.pages.job_detail.common import _derive_progress_from_ks
from openscientist.webapp_components.pages.job_detail.progress import job_progress


def _job(status: JobStatus) -> JobInfo:
    return JobInfo(
        job_id="discovery",
        research_question="Which markers replicate?",
        status=status,
        created_at="2026-01-01T00:00:00+00:00",
    )


@pytest.mark.parametrize(
    ("status", "now", "next_step"),
    [
        (JobStatus.PENDING, "Waiting to start", "not known"),
        (JobStatus.QUEUED, "Waiting for a job slot", "queue"),
        (JobStatus.RUNNING, "Running iteration 2", "if another iteration"),
        (JobStatus.AWAITING_FEEDBACK, "Paused", "15 minutes"),
        (JobStatus.GENERATING_REPORT, "Writing", "Report"),
        (JobStatus.COMPLETED, "Research complete", "Open Report"),
        (JobStatus.FAILED, "Job failed", "Research Log"),
        (JobStatus.CANCELLED, "Job cancelled", "No further work"),
    ],
)
def test_progress_follows_the_job_state(status: JobStatus, now: str, next_step: str) -> None:
    knowledge = {
        "iteration": 2,
        "agent_status": "Searching for more...",
        "findings": [{"id": "F001"}, {"id": "F002"}],
        "literature": [{"id": "L001"}],
        "iteration_summaries": [{"iteration": 1}],
    }
    job = _job(status)
    job.iterations_completed = 0 if status in (JobStatus.PENDING, JobStatus.QUEUED) else 1
    progress = job_progress(job, knowledge, can_edit=True, show_costs=True, current_iteration=2)
    assert progress.so_far.endswith("2 findings (F002) · 1 paper (L001)")
    assert now in progress.doing_now
    assert next_step in progress.coming_next
    assert "Searching" not in str(progress)


@pytest.mark.parametrize("status", [JobStatus.QUEUED, JobStatus.PENDING])
def test_setup_seeds_the_first_iteration_before_any_work_is_done(status: JobStatus) -> None:
    assert _derive_progress_from_ks({"iteration": 1}, status, 1) == (0, 0)
    assert _derive_progress_from_ks(None, status, 1) == (0, 0)


def test_interrupted_first_iteration_has_no_confirmed_completions() -> None:
    job = _job(JobStatus.COMPLETED)
    job.stop_note = "Stopped by the user before any of its 5 iterations completed."
    job.iterations_completed = 1
    assert job_progress(job, None, can_edit=True, show_costs=True).so_far == "Job submitted"


def test_a_queue_hold_uses_the_viewers_cost_policy() -> None:
    job = _job(JobStatus.QUEUED)
    job.queue_reason = "Project monthly spend limit of $100 reached."
    assert job_progress(job, None, can_edit=True, show_costs=True).doing_now == job.queue_reason
    hidden = job_progress(job, None, can_edit=True, show_costs=False)
    assert hidden.doing_now == "The project reached its monthly cost limit."


def test_coinvestigation_does_not_promise_a_pause_after_the_last_iteration() -> None:
    job = _job(JobStatus.RUNNING)
    job.investigation_mode = "coinvestigate"
    job.max_iterations = 2
    first = job_progress(job, None, can_edit=True, show_costs=True, current_iteration=1)
    assert "feedback" in first.coming_next
    job.status = JobStatus.AWAITING_FEEDBACK
    paused = job_progress(job, {"iteration": 2}, can_edit=False, show_costs=True)
    assert "An editor" in paused.coming_next
    job.status = JobStatus.RUNNING
    final = job_progress(job, None, can_edit=True, show_costs=True, current_iteration=2)
    assert "report" in final.coming_next


def test_stopping_takes_precedence_over_requests_for_feedback() -> None:
    job = _job(JobStatus.AWAITING_FEEDBACK)
    job.stop_request = "Stopped by the user"
    stopping = job_progress(job, None, can_edit=True, show_costs=True)
    assert stopping.doing_now == "Stop requested."
    assert "report" in stopping.coming_next
    job.status = JobStatus.COMPLETED
    job.stop_note = "Stopped by the user"
    stopped = job_progress(job, None, can_edit=True, show_costs=True)
    assert stopped.doing_now == "Research stopped early."
    assert "Open Report" in stopped.coming_next
