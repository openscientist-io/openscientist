"""Tests for job-detail action gating (admin "Regenerate report")."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation

from openscientist.job.types import FailedPhase, JobInfo, JobStatus
from openscientist.webapp_components.pages.job_detail import iterations, report
from openscientist.webapp_components.utils.permissions import AdminAccess
from tests.db_outage import Forwarder


def _context(status: JobStatus, failed_phase: FailedPhase | None = None) -> SimpleNamespace:
    """Minimal stand-in carrying only what _can_regenerate_report reads."""
    return SimpleNamespace(
        job_info=JobInfo(
            job_id="job-1",
            research_question="Q?",
            status=status,
            created_at="2026-11-18T00:00:00",
            failed_phase=failed_phase,
        )
    )


def _action_context() -> SimpleNamespace:
    """Stand-in for the regenerate action handler with a recording manager."""
    return SimpleNamespace(
        job_id="job-1",
        job_manager=SimpleNamespace(regenerate_report=AsyncMock()),
    )


@pytest.mark.parametrize(
    "is_admin,status,failed_phase,expected",
    [
        (True, JobStatus.COMPLETED, None, True),
        (False, JobStatus.COMPLETED, None, False),
        (True, JobStatus.RUNNING, None, False),
        (True, JobStatus.FAILED, FailedPhase.REPORT, True),
        (False, JobStatus.FAILED, FailedPhase.REPORT, False),
        (True, JobStatus.FAILED, FailedPhase.ITERATIONS, False),
        (True, JobStatus.FAILED, None, False),
        (False, JobStatus.RUNNING, None, False),
    ],
)
def test_can_regenerate_report_gating(
    is_admin: bool, status: JobStatus, failed_phase: FailedPhase | None, expected: bool
) -> None:
    with patch.object(report, "is_current_user_admin", return_value=is_admin):
        assert report._can_regenerate_report(_context(status, failed_phase)) is expected  # type: ignore[arg-type]


async def test_regenerate_action_blocks_non_admin_server_side() -> None:
    """The action handler re-checks admin and never reaches the manager for a
    non-admin, even if the button were somehow triggered."""
    context = _action_context()
    with (
        patch.object(report, "admin_access", AsyncMock(return_value=None)),
        patch.object(report, "ui"),  # swallow notify/navigate
    ):
        await report._regenerate_report(context)  # type: ignore[arg-type]
    context.job_manager.regenerate_report.assert_not_called()


async def test_regenerate_action_calls_manager_for_admin() -> None:
    """An admin action reaches the manager with the job id."""
    context = _action_context()
    with (
        patch.object(report, "admin_access", AsyncMock(return_value=AdminAccess())),
        patch.object(report, "ui"),  # swallow notify/navigate
    ):
        await report._regenerate_report(context)  # type: ignore[arg-type]
    context.job_manager.regenerate_report.assert_awaited_once_with("job-1")


class TestTimelineHeaderText:
    """The per-iteration timeline header must not mislabel a summary-less
    iteration as 'Completed' (which reads as the whole job being done)."""

    def test_strapline_wins(self) -> None:
        assert iterations._timeline_header_text("Found X", "long summary", False) == "Found X"

    def test_summary_used_when_no_strapline(self) -> None:
        assert iterations._timeline_header_text("", "Did Y", False) == "Did Y"

    def test_in_progress_without_summary(self) -> None:
        assert iterations._timeline_header_text("", "", True) == "Investigation in progress..."

    def test_no_summary_no_activity_is_not_labelled_completed(self) -> None:
        # The regression: a finished iteration with no summary used to say
        # "Completed". With no activity either, say so plainly.
        out = iterations._timeline_header_text("", "", False, has_activity=False)
        assert out == "No activity or summary recorded"
        assert out != "Completed"

    def test_activity_without_summary_is_distinguished(self) -> None:
        # An iteration that did work but skipped save_iteration_summary must not
        # read as idle (and must not say "Completed").
        out = iterations._timeline_header_text("", "", False, has_activity=True)
        assert out == "Activity logged, but no summary recorded"
        assert out != "Completed"

    def test_in_progress_suffix_on_strapline(self) -> None:
        assert iterations._timeline_header_text("Found X", "", True) == "Found X [in progress]"


class TestDownloadArtifactsZipStreamsOverHttp:
    def test_triggers_http_download_of_session_route(self) -> None:
        with patch.object(report, "ui") as mock_ui:
            report._download_artifacts_zip("job-1")

        mock_ui.download.assert_called_once_with("/web/jobs/job-1/artifacts.zip")


class TestDownloadPdfReport:
    """Report downloads use the authenticated HTTP route."""

    def test_download_uses_authenticated_report_route(self) -> None:
        with patch.object(report, "ui") as mock_ui:
            report._download_pdf_report("job-9")
        mock_ui.download.assert_called_once_with("/web/jobs/job-9/report.pdf")


@pytest.mark.parametrize("direct_access", [True, False])
@pytest.mark.parametrize("has_markdown", [True, False])
def test_pdf_button_requires_the_markdown_report(tmp_path, direct_access, has_markdown) -> None:
    report_path = tmp_path / "final_report.md"
    (tmp_path / "final_report.pdf").write_bytes(b"CACHED-PRIVATE-REPORT")
    if has_markdown:
        report_path.write_text("# Report")
    context = SimpleNamespace(job_dir=tmp_path, job_id="job-9", direct_access=direct_access)
    with (
        patch.object(report, "ui") as mock_ui,
        patch.object(report, "_can_regenerate_report", return_value=False),
    ):
        report._render_report_actions(context)  # type: ignore[arg-type]
    expected = "Download PDF" if has_markdown else "PDF unavailable"
    assert mock_ui.button.call_args_list[0].args[0] == expected


async def test_confirming_the_regeneration_launches_it_and_reloads_the_page(
    database: Forwarder, admin_token: str
) -> None:
    context = _action_context()
    clients: list[Client] = []

    def page() -> None:
        clients.append(ui.context.client)
        ui.button("Ask", on_click=lambda: report._confirm_regenerate_report(context))  # type: ignore[arg-type]

    async with user_simulation(root=page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        browser.find("Ask").click()
        [dialog] = browser.find(ui.dialog).elements
        assert dialog.value
        browser.find(kind=ui.button, content="Regenerate").click()
        deadline = time.monotonic() + 5
        while len(clients) < 2:
            assert time.monotonic() < deadline, "the page did not reload"
            await asyncio.sleep(0.02)
        assert not dialog.value
        assert browser.notify.messages == [
            "Regenerating report. This page will update when it finishes."
        ]

    context.job_manager.regenerate_report.assert_awaited_once_with("job-1")
