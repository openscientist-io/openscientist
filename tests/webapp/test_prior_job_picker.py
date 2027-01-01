"""The New Job page creates a job reading the earlier jobs picked on it."""

from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import select

from openscientist.database.models import Job
from openscientist.database.session import get_admin_session
from openscientist.prior_jobs import MAX_PRIOR_JOBS, job_prior_job_rows
from openscientist.webapp_components.pages.new_job import new_job_page
from tests.test_job_manager import _new_manager
from tests.webapp import test_datasets_pages
from tests.webapp.test_admin_datasets_panel import _rows_once
from tests.webapp.test_datasets_pages import _Visitors

visitors = test_datasets_pages.visitors


@pytest.mark.asyncio
async def test_new_job_submits_picked_earlier_jobs(visitors: _Visitors, tmp_path: Path) -> None:
    async with get_admin_session() as session:
        prior = Job(
            owner_id=visitors.reader_id,
            research_question="Which genes drive fibrosis?",
            short_title="Fibrosis drivers",
            status="completed",
        )
        session.add(prior)
        await session.commit()
    manager = _new_manager(tmp_path)
    with (
        patch("openscientist.web_app.get_job_manager", return_value=manager),
        patch(
            "openscientist.webapp_components.pages.new_job.check_provider_config",
            return_value=(True, "Anthropic", []),
        ),
        patch.object(manager, "start_job"),
        patch("nicegui.ui.navigate.to"),
    ):
        async with user_simulation(root=new_job_page) as browser:
            browser.http_client.cookies.set("session_token", visitors.reader)
            await browser.open("/")
            await browser.should_see("No earlier jobs picked.", retries=50)
            browser.find(ui.textarea).type("What came after the fibrosis study?")
            browser.find(kind=ui.button, content="Add earlier jobs").click()
            [row] = await _rows_once(browser, "prior-job-picker", lambda rows: len(rows) == 1)
            assert row["title"] == "Fibrosis drivers"
            browser.find(kind=ui.table, marker="prior-job-picker").trigger(
                "selection", {"added": True, "rows": [row], "keys": [row["id"]]}
            )
            browser.find(kind=ui.button, content="Done").click()
            await browser.should_see("1 earlier job picked")
            browser.find(kind=ui.button, content="Start discovery").click()
            await browser.should_see("created and started!", retries=50)
    async with get_admin_session() as session:
        [job] = await session.scalars(
            select(Job).where(Job.owner_id == visitors.reader_id, Job.id != prior.id)
        )
    rows, _ = await job_prior_job_rows(visitors.reader_id, job.id, 0, 10)
    assert [entry.id for entry in rows] == [prior.id]


@pytest.mark.asyncio
async def test_the_picker_keeps_at_most_the_limit_and_a_chip_unpicks(
    visitors: _Visitors,
) -> None:
    async with get_admin_session() as session:
        session.add(
            Job(
                owner_id=visitors.reader_id,
                research_question="Which genes drive fibrosis?",
                short_title="Fibrosis drivers",
                status="completed",
            )
        )
        await session.commit()
    rows = [
        {"id": str(uuid4()), "title": f"Study {index}", "status": "Completed", "ended": ""}
        for index in range(MAX_PRIOR_JOBS + 1)
    ]
    with patch(
        "openscientist.webapp_components.pages.new_job.check_provider_config",
        return_value=(True, "Anthropic", []),
    ):
        async with user_simulation(root=new_job_page) as browser:
            browser.http_client.cookies.set("session_token", visitors.reader)
            await browser.open("/")
            await browser.should_see("No earlier jobs picked.", retries=50)
            browser.find(kind=ui.button, content="Add earlier jobs").click()
            await _rows_once(browser, "prior-job-picker", lambda listed: len(listed) == 1)
            picker = browser.find(kind=ui.table, marker="prior-job-picker")
            picker.trigger(
                "selection", {"added": True, "rows": rows, "keys": [row["id"] for row in rows]}
            )
            browser.find(kind=ui.button, content="Done").click()
            await browser.should_see(f"A job reads at most {MAX_PRIOR_JOBS} earlier jobs")
            await browser.should_see("No earlier jobs picked.")

            picker.trigger(
                "selection",
                {"added": False, "rows": rows[2:], "keys": [row["id"] for row in rows[2:]]},
            )
            browser.find(kind=ui.button, content="Done").click()
            await browser.should_see("2 earlier jobs picked")
            first_chip = next(iter(browser.find(kind=ui.chip, content="Study 0").elements))
            first_chip.set_value(False)
            await browser.should_see("1 earlier job picked")
            await browser.should_not_see("Study 0")
