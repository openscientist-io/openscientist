"""Report tab: downloads, regeneration and the report view."""

import asyncio
import logging
from pathlib import Path

from nicegui import ui
from nicegui.elements.tabs import Tab, TabPanel
from nicegui.events import ValueChangeEventArguments

from openscientist.artifact_packager import MAX_ARTIFACT_FILE_SIZE_BYTES
from openscientist.auth import is_current_user_admin
from openscientist.job.types import JobStatus
from openscientist.job_files import (
    job_file_exists,
    try_open_job_file,
)
from openscientist.report.download import report_source_available
from openscientist.report.renderer import render_report_html
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.dialogs import render_dialog_title
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)


def _download_artifacts_zip(job_id: str) -> None:
    ui.download(f"/web/jobs/{job_id}/artifacts.zip")


def _download_pdf_report(job_id: str) -> None:
    ui.download(f"/web/jobs/{job_id}/report.pdf")


def _can_regenerate_report(context: _JobDetailContext) -> bool:
    """Whether the admin "Regenerate report" control should be shown.

    Admin-only, and only for a job whose findings are complete, one that
    completed or failed writing its report.
    """
    return is_current_user_admin() and context.job_info.report_regenerable


async def _regenerate_report(context: _JobDetailContext) -> None:
    """Admin action: re-run only the report-generation phase for this job.

    Launches the agent container in report-only mode (the discovery iterations
    are not re-run; the persisted findings are reused). Overwrites the existing
    final report, so the caller confirms first.
    """
    # Server-side authorization: the caller's session and admin flag are
    # re-read from the database at action time, so an admin who was logged
    # out, demoted or deleted loses the action in an open tab.
    if await admin_access() is None:
        return
    try:
        await context.job_manager.regenerate_report(context.job_id)
    except ValueError as exc:
        ui.notify(str(exc), type="negative")
        return
    except Exception:
        logger.exception("Failed to start report regeneration for job %s", context.job_id)
        ui.notify("Failed to start report regeneration. Please try again.", type="negative")
        return
    ui.notify("Regenerating report. This page will update when it finishes.", type="positive")
    ui.navigate.reload()


def _confirm_regenerate_report(context: _JobDetailContext) -> None:
    """Confirm before overwriting the existing report."""
    with ui.dialog() as dialog, ui.card():
        render_dialog_title(dialog, "Regenerate report?").classes("text-lg font-bold")
        ui.label(
            "This re-runs only the report-generation step using the existing "
            "findings and replaces any current report. The investigation "
            "iterations are not re-run."
        ).classes("text-sm text-gray-600")
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancel", on_click=dialog.close).props("flat color=grey")

            async def _confirm() -> None:
                dialog.close()
                await _regenerate_report(context)

            ui.button("Regenerate", on_click=_confirm).props("color=primary")
    dialog.open()


def _render_report_actions(context: _JobDetailContext) -> None:
    with ui.row().classes("w-full justify-end mb-4 gap-2"):
        if report_source_available(context.job_dir):
            ui.button(
                "Download PDF",
                on_click=lambda: _download_pdf_report(context.job_id),
                icon="picture_as_pdf",
            ).props("color=primary")
        else:
            ui.button("PDF Unavailable", icon="picture_as_pdf").props("color=grey outline disabled")

        ui.button(
            "Download All Artifacts",
            on_click=lambda: _download_artifacts_zip(context.job_id),
            icon="folder_zip",
        ).props("color=accent outline")

        if _can_regenerate_report(context):
            _render_regenerate_button(context)


def _render_regenerate_button(context: _JobDetailContext) -> None:
    with ui.button(
        "Regenerate Report",
        on_click=lambda: _confirm_regenerate_report(context),
        icon="refresh",
    ).props("color=warning outline"):
        ui.tooltip("Admin: re-run the report step using existing findings")


def _render_report_regeneration_notices(context: _JobDetailContext) -> None:
    """For an admin, the regeneration of a job that failed writing its report,
    and why the last regeneration of a completed job failed."""
    if not is_current_user_admin():
        return
    job_info = context.job_info
    if job_info.status is JobStatus.COMPLETED and job_info.error:
        render_alert_banner(
            title="The last report regeneration failed",
            message=job_info.error,
            severity="warning",
        )
    elif job_info.status is JobStatus.FAILED and job_info.report_regenerable:
        with ui.row().classes("w-full justify-end px-4"):
            _render_regenerate_button(context)


def _report_html_available(job_dir: Path) -> bool:
    """Whether the job saved an HTML report of a size the web serves."""
    job_file = try_open_job_file(
        job_dir, "final_report.html", max_size=MAX_ARTIFACT_FILE_SIZE_BYTES
    )
    if job_file is None:
        return False
    job_file.close()
    return True


def _report_frame() -> ui.element:
    """An iframe for the report, which keeps its CSS from leaking into the page."""
    return (
        ui.element("iframe")
        .props('frameborder="0"')
        .style("width: 100%; height: 80vh; border: 1px solid #ddd; border-radius: 8px;")
    )


def _load_report(frame: ui.element, job_dir: Path) -> None:
    frame.props(f'src="/web/jobs/{job_dir.name}/report.html"')


def _render_report_html_iframe(job_dir: Path, tabs: ui.tabs, report_tab: ui.tab) -> None:
    """Frame the report of a job that saved its HTML.

    The frame stays in the page across tab switches, so it gets its source
    when the Report tab first opens and keeps it, and a page that never shows
    the report never has the route render it.
    """
    frame = _report_frame()

    def _load_on_first_visit(e: ValueChangeEventArguments[str | Tab | TabPanel | None]) -> None:
        if e.value == report_tab.props["name"] and "src" not in frame.props:
            _load_report(frame, job_dir)

    tabs.on_value_change(_load_on_first_visit)


def _report_renders(job_dir: Path) -> bool:
    try:
        render_report_html(job_dir / "final_report.md", job_dir)
    except Exception:
        logger.warning("The report of job %s cannot be rendered", job_dir.name, exc_info=True)
        return False
    return True


def _render_report_without_saved_html(
    context: _JobDetailContext, tabs: ui.tabs, report_tab: ui.tab
) -> None:
    """Frame the report of a job that saved no HTML, or say that it cannot be
    rendered, which nothing has established for such a job. The check runs when
    the Report tab first opens, off the event loop."""
    job_dir = context.job_dir
    container = ui.column().classes("w-full")
    visited = False

    async def _show_on_first_visit(
        e: ValueChangeEventArguments[str | Tab | TabPanel | None],
    ) -> None:
        nonlocal visited
        if e.value != report_tab.props["name"] or visited:
            return
        visited = True
        renders = await asyncio.to_thread(_report_renders, job_dir)
        if container.is_deleted:
            return
        with container:
            if renders:
                _load_report(_report_frame(), job_dir)
                return
            _render_report_problem(
                context,
                title="This report cannot be shown",
                reason="The page could not be made from the report's Markdown.",
            )
            ui.button(
                "Download Markdown",
                on_click=lambda: ui.download(f"/web/jobs/{job_dir.name}/files/final_report.md"),
                icon="description",
            ).props("color=primary outline").classes("self-end")

    tabs.on_value_change(_show_on_first_visit)


def _regeneration_step(context: _JobDetailContext) -> str:
    if _can_regenerate_report(context):
        return "You can regenerate the report from them."
    if context.is_owner:
        return (
            "An administrator can regenerate the report from them once you share this job "
            "with their account."
        )
    return "An administrator with access to this job can regenerate the report from them."


def _render_report_problem(context: _JobDetailContext, *, title: str, reason: str) -> None:
    render_alert_banner(
        title=title,
        message=(
            f"{reason} The findings are still in the Research Log tab. "
            f"{_regeneration_step(context)}"
        ),
        severity="error",
        inset=False,
    )


def _render_missing_report_state(context: _JobDetailContext) -> None:
    if context.job_info.status == JobStatus.GENERATING_REPORT:
        ui.label("Report is being generated...").classes("text-gray-500 italic")
        return
    if context.job_info.status is JobStatus.COMPLETED:
        _render_report_problem(
            context,
            title="This job has no report",
            reason="The job completed, but its report file is missing.",
        )
        if _can_regenerate_report(context):
            with ui.row().classes("w-full justify-end"):
                _render_regenerate_button(context)
        return
    ui.label("Report will be available when job completes").classes("text-gray-500 italic")


def _render_report_tab(context: _JobDetailContext, tabs: ui.tabs, report_tab: ui.tab) -> None:
    report_path = context.job_dir / "final_report.md"

    # Only show the report when the job completed. The agent may write
    # final_report.md mid-run, but it is not ready for display until the
    # orchestrator marks the job completed.
    if context.job_info.status is not JobStatus.COMPLETED:
        _render_missing_report_state(context)
        return

    if job_file_exists(context.job_dir, report_path.name):
        _render_report_actions(context)
        if _report_html_available(context.job_dir):
            _render_report_html_iframe(context.job_dir, tabs, report_tab)
        elif report_source_available(context.job_dir):
            _render_report_without_saved_html(context, tabs, report_tab)
        else:
            _render_report_problem(
                context,
                title="This report is too large to show",
                reason=(
                    "The report file is over the limit of "
                    f"{MAX_ARTIFACT_FILE_SIZE_BYTES // 2**20} MB."
                ),
            )
        return

    _render_missing_report_state(context)
