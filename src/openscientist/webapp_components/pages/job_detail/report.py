"""Report tab: downloads, regeneration and the report view."""

import asyncio
import logging
import re
from pathlib import Path

from markdown import Markdown  # type: ignore[import-untyped]
from nicegui import ui
from nicegui.elements.markdown import prepare_content
from nicegui.elements.tabs import Tab, TabPanel
from nicegui.events import ValueChangeEventArguments

from openscientist.artifact_packager import MAX_ARTIFACT_FILE_SIZE_BYTES
from openscientist.auth import is_current_user_admin
from openscientist.job.types import JobStatus
from openscientist.job_files import (
    job_file_exists,
    read_job_file_text,
    try_open_job_file,
)
from openscientist.report.download import report_source_available
from openscientist.report.md_figure_ext import FigureExtension
from openscientist.report.processor import resolve_figure_tags
from openscientist.webapp_components.components.agent_markdown import render_agent_markdown
from openscientist.webapp_components.components.badges import transform_pmid_references
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)

#: Sizes for a report shown as a section of the page, whose markdown NiceGUI
#: otherwise sizes as a page of its own.
_REPORT_MARKDOWN_CLASSES = (
    "w-full [&_h1]:text-2xl [&_h2]:text-xl [&_h3]:text-lg [&_:is(h4,h5,h6)]:text-base "
    "[&_:is(h1,h2,h3,h4,h5,h6)]:font-semibold "
    "[&_figure]:my-6 [&_figure]:mx-0 [&_figure]:text-center [&_figure_img]:mx-auto "
    "[&_figcaption]:mt-2 [&_figcaption]:text-sm [&_figcaption]:text-gray-600"
)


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
    ui.navigate.to(f"/job/{context.job_id}")


def _confirm_regenerate_report(context: _JobDetailContext) -> None:
    """Confirm before overwriting the existing report."""
    with ui.dialog() as dialog, ui.card():
        ui.label("Regenerate report?").classes("text-lg font-bold")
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
    """Whether the report route can serve the job's HTML report, which it
    refuses when the file exceeds the size cap, so a too large file falls
    back to the markdown view rather than a frame that 404s."""
    job_file = try_open_job_file(
        job_dir, "final_report.html", max_size=MAX_ARTIFACT_FILE_SIZE_BYTES
    )
    if job_file is None:
        return False
    job_file.close()
    return True


def _render_report_html_iframe(job_dir: Path, tabs: ui.tabs, report_tab: ui.tab) -> None:
    """Render HTML report in an iframe to avoid CSS leakage.

    The frame stays in the page across tab switches, so it gets its source
    when the Report tab first opens and keeps it, and a page that never shows
    the report never has the route render it.
    """
    if not _report_html_available(job_dir):
        return
    frame = (
        ui.element("iframe")
        .props('frameborder="0"')
        .style("width: 100%; height: 80vh; border: 1px solid #ddd; border-radius: 8px;")
    )

    def _load_on_first_visit(e: ValueChangeEventArguments[str | Tab | TabPanel | None]) -> None:
        if e.value == report_tab.props["name"] and "src" not in frame.props:
            frame.props(f'src="/web/jobs/{job_dir.name}/report.html"')

    tabs.on_value_change(_load_on_first_visit)


def _show_figures(markdown: str, job_dir: Path) -> str:
    """The report's markdown with its figure codes replaced by the figures,
    linked to the route that serves the job's files."""
    figures = Markdown(
        extensions=[
            FigureExtension(
                provenance_dir=str(job_dir / "provenance"),
                files_url=f"/web/jobs/{job_dir.name}/files/",
            )
        ]
    )
    return resolve_figure_tags(markdown, figures.convert)


def _transformed_report_markdown(report_path: Path) -> str | None:
    """The report's markdown with its figures shown and PMID links transformed,
    its HTML conversion already computed.

    The conversion is the one NiceGUI's markdown element performs at creation,
    so precomputing it warms the content cache that the element call then
    consults, and a large report keeps the event loop free.
    """
    report_content = read_job_file_text(
        report_path.parent, report_path.name, max_size=MAX_ARTIFACT_FILE_SIZE_BYTES
    )
    if report_content is None:
        return None
    # A PubMed badge is markup, which would break the figure's alt attribute.
    content = "".join(
        part if part.startswith("<figure") else transform_pmid_references(part)
        for part in re.split(
            r"(<figure\b.*?</figure>)",
            _show_figures(report_content, report_path.parent),
            flags=re.DOTALL,
        )
    )
    prepare_content(content, extras=" ".join(ui.markdown.default_extras))
    return content


async def _render_report_markdown(container: ui.column, report_path: Path) -> None:
    """Convert the markdown off the event loop and render it into ``container``.

    The conversion warms NiceGUI's markdown content cache, so creating the
    element stays cheap. A client that disconnected during the conversion is
    skipped.
    """
    content = await asyncio.to_thread(_transformed_report_markdown, report_path)
    if container.is_deleted:
        return
    container.clear()
    if content is None:
        if job_file_exists(report_path.parent, report_path.name):
            with container:
                ui.label("The report is too large to show.").classes("text-gray-500 italic")
        return
    with container:
        render_agent_markdown(content).classes(_REPORT_MARKDOWN_CLASSES)


def _render_lazy_markdown_report(tabs: ui.tabs, report_tab: ui.tab, report_path: Path) -> None:
    """The markdown report view for jobs whose HTML report is missing.

    The page build only places a loading state. The conversion runs when the
    tab is first shown, so a large report cannot push the build past the
    response deadline. Reopenings reuse the rendered report.
    """
    rendered = {"value": False}
    container = ui.column().classes("w-full")
    with container:
        ui.label("Converting the report...").classes("text-sm text-gray-400 italic")

    async def _activate_report_tab(
        e: ValueChangeEventArguments[str | Tab | TabPanel | None],
    ) -> None:
        if e.value != report_tab.props["name"] or rendered["value"]:
            return
        rendered["value"] = True
        try:
            await _render_report_markdown(container, report_path)
        except BaseException:
            rendered["value"] = False
            raise

    tabs.on_value_change(_activate_report_tab)


def _missing_report_next_step(context: _JobDetailContext) -> str:
    if _can_regenerate_report(context):
        return "You can regenerate the report from them."
    if context.is_owner:
        return (
            "An administrator can regenerate the report from them once you share this job "
            "with their account."
        )
    return "An administrator with access to this job can regenerate the report from them."


def _render_missing_report_state(context: _JobDetailContext) -> None:
    if context.job_info.status == JobStatus.GENERATING_REPORT:
        ui.label("Report is being generated...").classes("text-gray-500 italic")
        return
    if context.job_info.status is JobStatus.COMPLETED:
        render_alert_banner(
            title="This job has no report",
            message=(
                "The job completed, but its report file is missing. The findings are still in "
                f"the Research Log tab. {_missing_report_next_step(context)}"
            ),
            severity="error",
            inset=False,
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
        # Prefer HTML report (with embedded figures) over raw markdown, when
        # the report route can serve it.
        if _report_html_available(context.job_dir):
            _render_report_html_iframe(context.job_dir, tabs, report_tab)
        else:
            _render_lazy_markdown_report(tabs, report_tab, report_path)
        return

    _render_missing_report_state(context)
