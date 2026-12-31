from datetime import UTC, datetime
from uuid import uuid4

import pytest

from openscientist.admin_settings import CostView
from openscientist.database.models import Job
from openscientist.job.types import JobInfo
from openscientist.webapp_components.pages.job_detail.timeline import _stats_badges
from openscientist.webapp_components.pages.jobs_list import _job_cells, _ListedJob


@pytest.mark.parametrize("status,field", [("queued", "queue_reason"), ("completed", "stop_note")])
def test_hidden_cost_badges_remove_amounts(status: str, field: str) -> None:
    job = Job(owner_id=uuid4(), research_question="Question", status=status)
    job.id = uuid4()
    job.current_iteration = 0
    job.max_iterations = 5
    job.created_at = datetime.now(UTC)
    job.updated_at = job.created_at
    setattr(job, field, "Job cost limit of $10.00 reached: the job has spent $12.00.")
    info = JobInfo.from_db_model(job, 0, 0)
    badges = _stats_badges(info, 0, spend=12.0, costs=CostView())
    assert not any(label == "Spend" for label, _, _ in badges)
    assert "$" not in str(badges)
    assert "The job reached its cost limit." in str(badges)


def test_hidden_owned_rows_omit_cost_data() -> None:
    job = _ListedJob(
        id=uuid4(),
        question="Question",
        status="completed",
        error_message="Job cost limit of $10.00 reached: the job has spent $12.00.",
        current_iteration=0,
        max_iterations=5,
        created_at=datetime.now(UTC),
        is_public=False,
    )
    cells = _job_cells(job, {}, {job.id: 12.0}, CostView(), {})
    assert "cost" not in cells
    assert "$" not in str(cells)


def test_an_owned_row_shows_the_job_cost_without_the_project_amounts() -> None:
    job = _ListedJob(
        id=uuid4(),
        question="Question",
        status="failed",
        error_message="Project monthly spend limit of $50.00 reached: the project has spent $51.20.",
        current_iteration=0,
        max_iterations=5,
        created_at=datetime.now(UTC),
        is_public=False,
    )
    cells = _job_cells(job, {}, {job.id: 12.0}, CostView(job=True), {})
    assert cells["cost"] == "$12.00"
    assert cells["error"] == "The project reached its monthly cost limit."
