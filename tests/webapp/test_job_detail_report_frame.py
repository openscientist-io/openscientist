"""The Report tab frames the report's HTML when it is first opened.

A job without saved HTML has its report rendered from the markdown, and that
check runs when the tab is activated, never during the page build, so a large
report cannot push the build past NiceGUI's response deadline.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import app, background_tasks, ui
from nicegui.client import Client
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.artifact_packager import MAX_ARTIFACT_FILE_SIZE_BYTES
from openscientist.database.models import Job, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.db_outage import Forwarder
from tests.helpers import bounded_peak
from tests.webapp.conftest import ServedPage


class ReportJob(TypedDict):
    owner: User
    job_id: str
    token: str
    marker: str
    jobs_root: Path


@pytest_asyncio.fixture
async def report_job(test_engine: AsyncEngine, tmp_path: Path) -> AsyncIterator[ReportJob]:
    """A completed job owned by an approved user with a live login, whose
    directory holds a final report, all committed."""
    jobs_root = tmp_path / "jobs"
    marker = uuid4().hex
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"report-{uuid4().hex}@page.test", name="Report Owner", is_approved=True)
        db.add(owner)
        await db.flush()
        job = Job(owner_id=owner.id, research_question="Report render", status="completed")
        login, login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([job, login])
        await db.flush()
        job_dir = jobs_root / str(job.id)
        job_dir.mkdir(parents=True)
        (job_dir / "final_report.md").write_text(f"# Final report {marker}\n", encoding="utf-8")
        await db.commit()
    yield {
        "owner": owner,
        "job_id": str(job.id),
        "token": login_token,
        "marker": marker,
        "jobs_root": jobs_root,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


@pytest.fixture
def report_job_manager(report_job: ReportJob, monkeypatch: pytest.MonkeyPatch) -> JobManager:
    """Point the web's job manager at the test job directory."""
    manager = JobManager(jobs_dir=report_job["jobs_root"])
    monkeypatch.setattr(web_app._state, "job_manager", manager)
    return manager


def _build_report_page(report_job: ReportJob):
    """The real page build for the report job, with the signed-in user stored.

    The session-check deadline is its own concern, so the build runs without
    it.
    """
    owner = report_job["owner"]
    job_id = report_job["job_id"]

    async def build() -> None:
        app.storage.user.update(
            {
                "user_id": str(owner.id),
                "email": owner.email,
                "name": owner.name,
                "is_admin": False,
                "is_approved": True,
                "can_start_jobs": True,
                "authenticated": True,
            }
        )
        await job_detail_page.__wrapped__(job_id)  # type: ignore[attr-defined]

    return build


def _tabs(client: Client) -> ui.tabs:
    return next(element for element in client.elements.values() if isinstance(element, ui.tabs))


def _tab_names(client: Client) -> dict[str, str]:
    return {
        tab.props["label"]: tab.props["name"]
        for tab in client.elements.values()
        if isinstance(tab, ui.tab)
    }


def _texts(client: Client) -> list[str]:
    return [str(e.text) for e in client.elements.values() if isinstance(e, ui.label | ui.button)]


async def _settled(client: Client) -> None:
    """Open the Report tab and wait until it shows a frame or a banner."""
    _tabs(client).set_value(_tab_names(client)["Report"])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if _frames(client) or any("This report" in text for text in _texts(client)):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the Report tab showed nothing within 5 s")


def _frames(client: Client) -> list[ui.element]:
    return [element for element in client.elements.values() if element.tag == "iframe"]


@pytest.mark.asyncio
async def test_a_saved_html_report_loads_in_its_frame_on_the_first_visit_only(
    database: Forwarder,
    report_job: ReportJob,
    report_job_manager: JobManager,
    served_page: ServedPage,
) -> None:
    """A job that saved its HTML report frames it instead of the markdown
    view. The frame fetches nothing until the Report tab first opens, so a
    visit to the log does not render the report, and later visits keep the
    loaded frame instead of fetching the report again."""
    job_dir = report_job["jobs_root"] / report_job["job_id"]
    (job_dir / "final_report.html").write_text("<html><body>Saved</body></html>", "utf-8")
    client, frames = await served_page(
        report_job["token"],
        _build_report_page(report_job),
        _frames,
    )
    assert len(frames) == 1
    [frame] = frames
    assert "src" not in frame.props, "the frame fetched the report before the tab opened"

    names = _tab_names(client)
    tabs = _tabs(client)
    tabs.set_value(names["Report"])
    src = frame.props.get("src")
    assert src == f"/web/jobs/{report_job['job_id']}/report.html"

    tabs.set_value(names["Chat"])
    tabs.set_value(names["Report"])
    assert _frames(client) == [frame]
    assert frame.props["src"] == src


@pytest.mark.asyncio
async def test_a_report_without_saved_html_is_framed_when_the_tab_opens(
    database: Forwarder,
    report_job: ReportJob,
    report_job_manager: JobManager,
    served_page: ServedPage,
) -> None:
    client, frames = await served_page(report_job["token"], _build_report_page(report_job), _frames)
    assert frames == [], "the report was rendered during the page build"
    await _settled(client)
    [frame] = _frames(client)
    assert frame.props["src"] == f"/web/jobs/{report_job['job_id']}/report.html"

    names = _tab_names(client)
    _tabs(client).set_value(names["Chat"])
    _tabs(client).set_value(names["Report"])
    await asyncio.sleep(0.2)
    assert _frames(client) == [frame]


@pytest.mark.asyncio
async def test_a_report_that_cannot_be_rendered_says_so_and_offers_its_markdown(
    database: Forwarder,
    report_job: ReportJob,
    report_job_manager: JobManager,
    served_page: ServedPage,
) -> None:
    job_dir = report_job["jobs_root"] / report_job["job_id"]
    # A list nested deeper than the renderer can recurse.
    (job_dir / "final_report.md").write_text("\n".join("    " * i + "- x" for i in range(400)))
    client, _ = await served_page(report_job["token"], _build_report_page(report_job), _frames)
    await _settled(client)
    assert _frames(client) == []
    texts = _texts(client)
    assert "This report cannot be shown" in texts
    assert "Download Markdown" in texts


@pytest.mark.asyncio
async def test_an_oversized_report_is_said_to_be_too_large_without_being_read(
    database: Forwarder,
    report_job: ReportJob,
    report_job_manager: JobManager,
    served_page: ServedPage,
) -> None:
    job_dir = report_job["jobs_root"] / report_job["job_id"]
    os.truncate(job_dir / "final_report.md", MAX_ARTIFACT_FILE_SIZE_BYTES * 4)
    client, _ = await served_page(report_job["token"], _build_report_page(report_job), _frames)
    with bounded_peak():
        await _settled(client)
    assert _frames(client) == []
    texts = _texts(client)
    assert "This report is too large to show" in texts
    assert "Download Markdown" not in texts


@pytest.mark.asyncio
async def test_a_disconnect_while_the_report_renders_raises_nothing(
    database: Forwarder,
    report_job: ReportJob,
    report_job_manager: JobManager,
    served_page: ServedPage,
) -> None:
    client, _ = await served_page(report_job["token"], _build_report_page(report_job), _frames)
    _tabs(client).set_value(_tab_names(client)["Report"])
    activation = next(
        task for task in background_tasks.running_tasks if "_show_on_first_visit" in task.get_name()
    )
    client.delete()
    await activation
    assert _frames(client) == []
