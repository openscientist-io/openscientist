"""Shared context, knowledge-state loaders and the poll's snapshot for the job detail page."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from nicegui import ui
from sqlalchemy import select

from openscientist.admin_settings import NO_COSTS, CostView
from openscientist.database.models.job import Job as JobModel
from openscientist.database.models.job_data_file import JobDataFile
from openscientist.database.paging import count_rows
from openscientist.database.session import thread_safe_user_session
from openscientist.datasets import job_dataset_rows
from openscientist.job.types import JobInfo, JobStatus, completed_iterations
from openscientist.job_files import list_job_files
from openscientist.knowledge_state import KnowledgeState
from openscientist.knowledge_state_db import (
    JobPageSnapshot,
    analysis_log_action_counts,
    job_page_snapshot,
)
from openscientist.prior_jobs import job_prior_job_rows
from openscientist.webapp_components.components.common import render_page_title
from openscientist.webapp_components.components.dialogs import PreparedDialog
from openscientist.webapp_components.components.paged_table import TablePage
from openscientist.webapp_components.pages.job_detail.prompt import attachment_row

if TYPE_CHECKING:
    from openscientist.job_manager import JobManager

#: How many analysis log rows of each action type each iteration holds.
ActionCounts = dict[int, dict[str, int]]

logger = logging.getLogger(__name__)


def _report_tab_tooltip(status: JobStatus) -> str | None:
    """The tooltip of a disabled Report tab, or None when the tab is enabled.

    The report renders for completed jobs only, and a failed job has no
    report to show.
    """
    if status is JobStatus.COMPLETED:
        return None
    if status is JobStatus.FAILED:
        return "The job failed, so it has no report."
    return "The report is available once the job finishes."


def _chat_tab_tooltip(status: JobStatus) -> str | None:
    """The tooltip of a disabled Chat tab, or None when the tab is enabled.

    The assistant answers from the findings, which exist only after the job
    has finished.
    """
    if status is JobStatus.COMPLETED:
        return None
    return "Chat opens once the job finishes."


def _derive_progress_from_ks(
    ks_data: dict[str, Any] | None,
    status: str,
    default_iterations: int,
) -> tuple[int, int]:
    """Derive iteration/findings counts from already-loaded KS data."""
    if ks_data is None:
        return default_iterations, 0
    findings_count = len(ks_data.get("findings", []))
    ks_iteration = int(ks_data.get("iteration", 1))
    return completed_iterations(status, ks_iteration), findings_count


async def _load_knowledge_state(
    job_id: str, user_id: str
) -> tuple[dict[str, Any] | None, ActionCounts, str | None]:
    """Load the knowledge state and the analysis log's action counts,
    returning (data, counts, error_message)."""
    try:
        async with thread_safe_user_session(UUID(user_id)) as session:
            ks = await KnowledgeState.load_from_database(job_id, session)
            counts = await analysis_log_action_counts(session, UUID(job_id))
        return ks.to_dict(), counts, None
    except Exception as e:
        logger.warning("Failed to load knowledge state from database for %s: %s", job_id, e)
        return None, {}, "Knowledge state is unavailable. Please refresh the page."


@dataclass(frozen=True)
class _PageSnapshot:
    """What the page compares across ticks: the database's job probe plus the
    job's plot files, which the database never sees."""

    job: JobPageSnapshot
    plot_names: tuple[str, ...]


async def _page_snapshot(
    job_id: str, user_id: str, job_dir: Path
) -> tuple[JobModel, _PageSnapshot] | None:
    """The page's per-tick change probe, read as the page's viewer, or None
    once the caller may no longer see the job."""
    async with thread_safe_user_session(UUID(user_id)) as session:
        probe = await job_page_snapshot(session, UUID(job_id))
    if probe is None:
        return None
    job_row, db_snapshot = probe
    plot_names = tuple(
        name for name in list_job_files(job_dir, "provenance") if name.endswith((".png", ".json"))
    )
    return job_row, _PageSnapshot(job=db_snapshot, plot_names=plot_names)


async def load_attachment_page(
    job_id: str, user_id: str, _search: str, offset: int, limit: int
) -> TablePage:
    """The page of the job's attached files in upload order, read as the page's viewer."""
    listed = select(
        JobDataFile.id, JobDataFile.filename, JobDataFile.file_path, JobDataFile.file_size
    ).where(JobDataFile.job_id == UUID(job_id))
    async with thread_safe_user_session(UUID(user_id)) as session:
        total = await count_rows(session, listed)
        files = await session.execute(
            listed.order_by(JobDataFile.created_at, JobDataFile.id).offset(offset).limit(limit)
        )
        rows = [
            attachment_row(job_id, file_id, name, path, size)
            for file_id, name, path, size in files.tuples()
        ]
    return TablePage(rows, total)


_KIND_ICONS: dict[str | None, str] = {
    "genome": "sym_o_genetics",
    "ontology": "account_tree",
    "files": "table_chart",
    "files-tree": "table_chart",
}


async def load_job_dataset_page(
    job_id: str, user_id: str, _search: str, offset: int, limit: int
) -> TablePage:
    """The page by name of the job's dataset versions RLS shows the page's viewer."""
    rows, total = await job_dataset_rows(UUID(user_id), UUID(job_id), offset, limit)
    return TablePage(
        [
            {
                "slug": row.slug,
                "icon": _KIND_ICONS.get(row.kind, "dataset"),
                "label": row.name
                if row.version == row.latest
                else f"{row.name}, version {row.version}",
                "title": f"Version {row.version}, read-only at /datasets/{row.slug}",
            }
            for row in rows
        ],
        total,
    )


async def load_prior_job_page(
    job_id: str, user_id: str, _search: str, offset: int, limit: int
) -> TablePage:
    """The page of the job's earlier jobs RLS shows the page's viewer."""
    rows, total = await job_prior_job_rows(UUID(user_id), UUID(job_id), offset, limit)
    return TablePage(
        [{"id": str(row.id), "title": row.title} for row in rows],
        total,
    )


def _render_access_lost() -> None:
    """The page body once the caller can no longer view the job."""
    with ui.column().classes("w-full items-center mt-16 gap-4"):
        render_page_title("Access to this job has been revoked.", visible=True)
        ui.button("Back to jobs", on_click=lambda: ui.navigate.to("/jobs"))


@dataclass
class _JobDetailContext:
    job_id: str
    user_id: str
    job_manager: "JobManager"
    job_info: JobInfo
    is_owner: bool
    can_edit: bool
    owner_name: str | None
    job_dir: Path
    ks_data: dict[str, Any] | None
    action_counts: ActionCounts
    ks_load_error: str | None
    spend: float
    direct_access: bool
    state: dict[str, Any]
    share_dialog: PreparedDialog | None
    open_delete_dialog: Callable[[], Awaitable[None]] | None
    notifications_dialog: ui.dialog
    costs: CostView = NO_COSTS
