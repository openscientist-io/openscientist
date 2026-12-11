"""Jobs list page."""

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from nicegui import ui
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.auth import (
    can_current_user_start_jobs,
    get_current_user_id,
    is_current_user_admin,
    require_auth,
)
from openscientist.budget import format_spend, job_spends
from openscientist.database.models import Job, JobShare, User
from openscientist.database.models.finding import Finding
from openscientist.database.rls import set_current_user
from openscientist.database.session import get_admin_session, get_session_ctx
from openscientist.job.queue import QueueStanding, read_queue
from openscientist.job.types import JobStatus, completed_iterations
from openscientist.providers import check_provider_config
from openscientist.webapp_components.components.banners import (
    render_config_error_banner,
    render_pending_approval_notice,
)
from openscientist.webapp_components.components.common import (
    DEFAULT_LANGUAGE,
    render_permission_badge_slot,
    render_stat_badges,
    render_table_search,
)
from openscientist.webapp_components.components.dialogs import (
    owned_job_for_caller,
    render_delete_dialog,
    render_share_dialog,
)
from openscientist.webapp_components.components.feedback import render_feedback_button
from openscientist.webapp_components.components.job_table import (
    render_actions_slot_with_delete,
    render_cost_slot,
    render_job_id_slot,
    render_question_slot,
    render_status_cell_slot,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.queue import queue_explanation
from openscientist.webapp_components.utils import session_checked_timer

logger = logging.getLogger(__name__)

#: The research question wraps and clamps to three lines, the Job ID and the
#: stat columns drop out under 640px, so the table never runs past a phone
#: screen. The question cell opens the job, which stands in for the Job ID
#: badge on narrow screens, and its tooltip carries the full question.
_JOBS_TABLE_STYLES = """
<style>
.os-jobs-question {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: normal;
  overflow-wrap: anywhere;
  text-align: justify;
  -webkit-hyphens: auto;
  hyphens: auto;
  cursor: pointer;
}
@media (max-width: 640px) {
  .os-jobs-table .os-hide-phone { display: none; }
}
</style>
"""

#: A column that drops out on a phone, its cells and its header alike.
_HIDE_ON_PHONE = {"classes": "os-hide-phone", "headerClasses": "os-hide-phone"}

_OWNED_COLUMNS = [
    {"name": "job_id", "label": "Job ID", "field": "job_id", "align": "left", **_HIDE_ON_PHONE},
    {"name": "question", "label": "Research Question", "field": "question", "align": "left"},
    {"name": "status", "label": "Status", "field": "status", "align": "center"},
    {
        "name": "iterations",
        "label": "Iterations",
        "field": "iterations",
        "align": "center",
        **_HIDE_ON_PHONE,
    },
    {
        "name": "findings",
        "label": "Findings",
        "field": "findings",
        "align": "center",
        **_HIDE_ON_PHONE,
    },
    {"name": "cost", "label": "Cost", "field": "cost", "align": "center", **_HIDE_ON_PHONE},
    {"name": "created", "label": "Created", "field": "created", "align": "left", **_HIDE_ON_PHONE},
    {"name": "actions", "label": "Actions", "field": "actions", "align": "center"},
]

_SHARED_COLUMNS = [
    {"name": "job_id", "label": "Job ID", "field": "job_id", "align": "left", **_HIDE_ON_PHONE},
    {"name": "question", "label": "Research Question", "field": "question", "align": "left"},
    {"name": "owner", "label": "Owner", "field": "owner", "align": "left", **_HIDE_ON_PHONE},
    {
        "name": "permission",
        "label": "Permission",
        "field": "permission",
        "align": "center",
        **_HIDE_ON_PHONE,
    },
    {"name": "status", "label": "Status", "field": "status", "align": "center"},
    {
        "name": "iterations",
        "label": "Iterations",
        "field": "iterations",
        "align": "center",
        **_HIDE_ON_PHONE,
    },
    {
        "name": "findings",
        "label": "Findings",
        "field": "findings",
        "align": "center",
        **_HIDE_ON_PHONE,
    },
    {"name": "cost", "label": "Cost", "field": "cost", "align": "center", **_HIDE_ON_PHONE},
    {"name": "actions", "label": "Actions", "field": "actions", "align": "center"},
]


async def _batch_findings_counts(session: AsyncSession, job_ids: list[UUID]) -> dict[UUID, int]:
    """Batch-fetch findings counts for multiple jobs in one query."""
    if not job_ids:
        return {}
    stmt = (
        select(Finding.job_id, func.count())
        .where(Finding.job_id.in_(job_ids))
        .group_by(Finding.job_id)
    )
    result = await session.execute(stmt)
    return {job_id: count for job_id, count in result.all()}


def _render_badges(
    badges_container: ui.element,
    jobs: list[Job],
    spends: dict[UUID, float],
    badge_counts: dict[str, object],
    show_costs: bool = True,
) -> None:
    """Render aggregate job counters and the user's total spend, skipping the
    rebuild when what a previous render showed stays unchanged."""
    status_counts = {
        status.value: sum(1 for job in jobs if job.status == status.value) for status in JobStatus
    }
    total_cost = format_spend(sum(spends.get(job.id, 0.0) for job in jobs)) if show_costs else None
    shown: dict[str, object] = {**status_counts, "total_cost": total_cost}
    if shown == badge_counts:
        return
    badge_counts.clear()
    badge_counts.update(shown)
    badges_container.clear()
    with badges_container:
        render_stat_badges(
            [
                ("Total Jobs", len(jobs), ""),
                ("Running", status_counts.get("running", 0), "blue"),
                ("Completed", status_counts.get("completed", 0), "green"),
                *([("Total Cost", total_cost, "green")] if total_cost is not None else []),
            ]
        )


async def _fetch_owned_jobs(current_user_id: str) -> list[Job]:
    """Fetch jobs owned by current user under RLS."""
    async with get_session_ctx() as session:
        user_uuid = UUID(current_user_id)
        await set_current_user(session, user_uuid)
        result = await session.execute(
            select(Job).where(Job.owner_id == user_uuid).order_by(Job.created_at.desc())
        )
        return list(result.scalars().all())


async def _fetch_shared_jobs(current_user_id: str) -> list[tuple[Job, User, JobShare]]:
    """Fetch jobs shared with current user (owner join requires admin session)."""
    async with get_admin_session() as session:
        result = await session.execute(
            select(Job, User, JobShare)
            .join(JobShare, Job.id == JobShare.job_id)
            .join(User, Job.owner_id == User.id)
            .where(JobShare.shared_with_user_id == UUID(current_user_id))
            .order_by(Job.updated_at.desc())
        )
        return list(result.tuples().all())


async def _queue_standings(
    jobs: Iterable[Job], busy_job_ids: Callable[[], Collection[str]]
) -> dict[UUID, QueueStanding]:
    """The standing of each queued job in ``jobs``, none when the queue cannot
    be read, so the list still loads."""
    queued = [job.id for job in jobs if job.status == JobStatus.QUEUED.value]
    if not queued:
        return {}
    try:
        state = await read_queue(busy_job_ids())
    except Exception:
        logger.warning("Failed to read the queue for the jobs list", exc_info=True)
        return {}
    return {
        job_id: standing
        for job_id in queued
        if (standing := state.standing(str(job_id))) is not None
    }


def _queue_cells(standing: QueueStanding | None, show_costs: bool) -> dict[str, object]:
    if standing is None:
        return {}
    cells: dict[str, object] = {"queue_note": queue_explanation(standing, show_costs)}
    if standing.wait is not None:
        cells["queue_wait"] = standing.wait.figure
    return cells


def _owned_rows(
    db_jobs: list[Job],
    findings_counts: dict[UUID, int],
    spends: dict[UUID, float],
    show_costs: bool = True,
    *,
    standings: Mapping[UUID, QueueStanding],
) -> list[dict[str, Any]]:
    """Build owned-jobs table rows."""
    return [
        {
            "job_id": str(job.id),
            "question": job.research_question,
            "status": job.status,
            "error": (job.error_message if show_costs else hide_cost_amounts(job.error_message))
            or "",
            "iterations": f"{completed_iterations(job.status, job.current_iteration)}/{job.max_iterations}",
            "findings": findings_counts.get(job.id, 0),
            **({"cost": format_spend(spends.get(job.id, 0.0))} if show_costs else {}),
            "created": job.created_at.isoformat()[:19],
            "is_public": job.is_public,
            **_queue_cells(standings.get(job.id), show_costs),
            "can_share": True,
            "can_delete": True,
        }
        for job in db_jobs
    ]


def _shared_rows(
    shared_jobs: list[tuple[Job, User, JobShare]],
    findings_counts: dict[UUID, int],
    current_user_is_admin: bool,
    spends: dict[UUID, float],
    show_costs: bool = True,
    *,
    standings: Mapping[UUID, QueueStanding],
) -> list[dict[str, Any]]:
    """Build shared-jobs table rows."""
    rows: list[dict[str, Any]] = []
    for job, owner, share in shared_jobs:
        rows.append(
            {
                "job_id": str(job.id),
                "question": job.research_question,
                "owner": owner.name,
                "permission": share.permission_level,
                "status": job.status,
                "error": (job.error_message if show_costs else hide_cost_amounts(job.error_message))
                or "",
                "iterations": f"{completed_iterations(job.status, job.current_iteration)}/{job.max_iterations}",
                "findings": findings_counts.get(job.id, 0),
                **({"cost": format_spend(spends.get(job.id, 0.0))} if show_costs else {}),
                "created": job.created_at.isoformat()[:19],
                "is_public": job.is_public,
                **_queue_cells(standings.get(job.id), show_costs),
                "can_share": False,
                "can_delete": current_user_is_admin,
            }
        )
    return rows


@dataclass
class _JobList:
    """A tab's jobs table, with its search box, and the empty state and the load
    error that take its place."""

    table: ui.table
    search: ui.input
    empty: ui.element
    error: ui.label
    noun: str

    def set_cost_visibility(self, columns: list[dict[str, str]], show_costs: bool) -> None:
        if any(column["name"] == "cost" for column in self.table.columns) == show_costs:
            return
        self.table.columns = [
            column for column in columns if show_costs or column["name"] != "cost"
        ]
        if not show_costs:
            for row in self.table.rows:
                row.pop("cost", None)
                row["error"] = hide_cost_amounts(row.get("error")) or ""
        self.table.update()

    def show(self, rows: list[dict[str, Any]]) -> None:
        """Show ``rows`` or the empty state when there are none, keeping the wire
        quiet while the rows a previous load showed stay unchanged."""
        if rows != self.table.rows:
            self.table.rows = rows
            self.table.update()
        self.table.set_visibility(bool(rows))
        self.search.set_visibility(bool(rows))
        self.empty.set_visibility(not rows)
        self.error.set_visibility(False)

    def show_load_error(self) -> None:
        """Say the list could not be loaded, keeping the rows a previous load showed."""
        if self.table.rows:
            self.error.set_text(
                f"Couldn't refresh {self.noun}. Showing the last list loaded, retrying."
            )
        else:
            self.error.set_text(f"Couldn't load {self.noun}. Retrying.")
        self.error.set_visibility(True)
        self.table.set_visibility(bool(self.table.rows))
        self.search.set_visibility(bool(self.table.rows))
        self.empty.set_visibility(False)


async def _refresh_owned_jobs(
    *,
    current_user_id: str,
    badges_container: ui.element,
    badge_counts: dict[str, object],
    view: _JobList,
    busy_job_ids: Callable[[], Collection[str]],
) -> None:
    """Refresh owned jobs table and summary badges."""
    try:
        show_costs = await costs_visible(is_current_user_admin())
        view.set_cost_visibility(_OWNED_COLUMNS, show_costs)
        if not show_costs and badge_counts.get("total_cost") is not None:
            badges_container.clear()
            badge_counts.clear()
        db_jobs = await _fetch_owned_jobs(current_user_id)
        async with get_session_ctx() as session:
            user_uuid = UUID(current_user_id)
            await set_current_user(session, user_uuid)
            job_ids = [j.id for j in db_jobs]
            findings_counts = await _batch_findings_counts(session, job_ids)
            spends = await job_spends(session, job_ids) if show_costs else {}
    except Exception as exc:
        logger.error("Failed to load jobs: %s", exc, exc_info=True)
        view.show_load_error()
        return
    standings = await _queue_standings(db_jobs, busy_job_ids)
    _render_badges(badges_container, db_jobs, spends, badge_counts, show_costs)
    view.show(_owned_rows(db_jobs, findings_counts, spends, show_costs, standings=standings))


async def _refresh_shared_jobs(
    *,
    current_user_id: str,
    current_user_is_admin: bool,
    view: _JobList,
    busy_job_ids: Callable[[], Collection[str]],
) -> None:
    """Refresh shared jobs table."""
    try:
        show_costs = await costs_visible(is_current_user_admin())
        view.set_cost_visibility(_SHARED_COLUMNS, show_costs)
        shared_jobs = await _fetch_shared_jobs(current_user_id)
        job_ids = [job.id for job, _, _ in shared_jobs]
        async with get_admin_session() as session:
            findings_counts = await _batch_findings_counts(session, job_ids)
        # The spend is the recipient's view of the ledger, so it reads on the
        # recipient's own RLS session.
        async with get_session_ctx() as session:
            await set_current_user(session, UUID(current_user_id))
            spends = await job_spends(session, job_ids) if show_costs else {}
    except Exception as exc:
        logger.error("Failed to load shared jobs: %s", exc, exc_info=True)
        view.show_load_error()
        return
    standings = await _queue_standings((job for job, _, _ in shared_jobs), busy_job_ids)
    view.show(
        _shared_rows(
            shared_jobs,
            findings_counts,
            current_user_is_admin,
            spends,
            show_costs,
            standings=standings,
        )
    )


def _render_load_error(marker: str) -> ui.label:
    """A hidden line where a failed load of a tab's list is reported."""
    error = ui.label().classes("w-full text-negative").mark(marker)
    error.set_visibility(False)
    return error


def _render_empty_state(
    marker: str, title: str, hint: str, *, new_job: bool, icon: str
) -> ui.element:
    """A hidden placeholder shown in place of a tab's table while it has no rows."""
    with ui.column().classes("w-full items-center gap-2 py-12").mark(marker) as empty:
        ui.icon(icon, size="lg").classes("text-grey-5")
        ui.label(title).classes("text-h6")
        ui.label(hint).classes("text-grey-7")
        if new_job:
            ui.button("New job", icon="add", on_click=lambda: ui.navigate.to("/new"))
    empty.set_visibility(False)
    return empty


async def _show_share_dialog(job_id: str) -> None:
    """Open the share dialog when the caller owns the job the event names."""
    if await owned_job_for_caller(job_id, get_current_user_id()) is None:
        return
    dialog = render_share_dialog(job_id)
    await dialog.open()


async def _show_delete_dialog(
    *,
    job_id: str,
    job_manager: Any,
    on_changed: Callable[[], Awaitable[None] | None],
) -> None:
    """Open the bin popup when the caller owns the job the event names, and
    refresh the table once the job ends or is deleted. A missing job and
    another user's job both open nothing, so the event reveals neither."""
    if await owned_job_for_caller(job_id, get_current_user_id()) is None:
        return
    dialog = render_delete_dialog(job_id, job_manager, on_deleted=on_changed, on_ended=on_changed)
    await dialog.open()


@ui.page("/jobs")
@require_auth
async def jobs_page() -> None:
    """Jobs list page."""
    from openscientist import web_app

    job_manager = web_app.get_job_manager()
    is_configured, provider_name, config_errors = check_provider_config()
    current_user_is_admin = is_current_user_admin()
    current_user_id = get_current_user_id()
    assert current_user_id is not None
    can_start_jobs = can_current_user_start_jobs()

    render_navigator(active_page="jobs", show_new_job=is_configured)
    ui.add_head_html(_JOBS_TABLE_STYLES)
    if not is_configured:
        render_config_error_banner(provider_name, config_errors)
    if not can_start_jobs:
        await render_pending_approval_notice(current_user_id)

    with ui.row().classes("w-full items-start no-wrap"):
        badges_container = ui.row().classes("grow")
        render_feedback_button()
    owned_badge_counts: dict[str, object] = {}

    with ui.tabs().classes("w-full") as tabs:
        my_jobs_tab = ui.tab("My Jobs", icon="work")
        shared_tab = ui.tab("Shared with me", icon="people")

    with ui.tab_panels(tabs, value=my_jobs_tab).classes("w-full"):
        with ui.tab_panel(my_jobs_tab):
            my_jobs_error = _render_load_error("owned-jobs-load-error")
            my_jobs_empty = _render_empty_state(
                "owned-jobs-empty",
                "No jobs yet",
                "Jobs you start show up here.",
                new_job=is_configured and can_start_jobs,
                icon="work_outline",
            )
            my_jobs_search = render_table_search("Search your jobs by ID, question or status")
            my_jobs_table = (
                ui.table(
                    columns=_OWNED_COLUMNS,
                    rows=[],
                    row_key="job_id",
                    pagination=10,
                )
                .classes("w-full os-jobs-table")
                .props(f"lang={DEFAULT_LANGUAGE}")
            )
            my_jobs_table.bind_filter_from(my_jobs_search, "value")
            my_jobs = _JobList(
                my_jobs_table, my_jobs_search, my_jobs_empty, my_jobs_error, "your jobs"
            )
            my_jobs_table.add_slot("body-cell-job_id", render_job_id_slot())
            my_jobs_table.add_slot("body-cell-question", render_question_slot())
            my_jobs_table.add_slot("body-cell-status", render_status_cell_slot())
            my_jobs_table.add_slot("body-cell-cost", render_cost_slot())
            my_jobs_table.add_slot("body-cell-actions", render_actions_slot_with_delete())
            my_jobs_table.on("view-job", lambda e: ui.navigate.to(f"/job/{e.args}"))
            my_jobs_table.on("share-job", lambda e: _show_share_dialog(e.args))

            async def refresh_my_jobs_table() -> None:
                await _refresh_owned_jobs(
                    current_user_id=current_user_id,
                    badges_container=badges_container,
                    badge_counts=owned_badge_counts,
                    view=my_jobs,
                    busy_job_ids=lambda: job_manager.busy_job_ids(),
                )

            my_jobs_table.on(
                "delete-job",
                lambda e: _show_delete_dialog(
                    job_id=e.args,
                    job_manager=job_manager,
                    on_changed=refresh_my_jobs_table,
                ),
            )

        with ui.tab_panel(shared_tab):
            shared_jobs_error = _render_load_error("shared-jobs-load-error")
            shared_jobs_empty = _render_empty_state(
                "shared-jobs-empty",
                "Nothing shared with you yet",
                "Jobs other people share with you show up here.",
                new_job=False,
                icon="people_outline",
            )
            shared_jobs_search = render_table_search(
                "Search shared jobs by ID, question, owner or status"
            )
            shared_jobs_table = (
                ui.table(
                    columns=_SHARED_COLUMNS,
                    rows=[],
                    row_key="job_id",
                    pagination=10,
                )
                .classes("w-full os-jobs-table")
                .props(f"lang={DEFAULT_LANGUAGE}")
            )
            shared_jobs_table.bind_filter_from(shared_jobs_search, "value")
            shared_jobs = _JobList(
                shared_jobs_table,
                shared_jobs_search,
                shared_jobs_empty,
                shared_jobs_error,
                "the shared jobs",
            )
            shared_jobs_table.add_slot("body-cell-job_id", render_job_id_slot())
            shared_jobs_table.add_slot("body-cell-question", render_question_slot())
            shared_jobs_table.add_slot("body-cell-status", render_status_cell_slot())
            shared_jobs_table.add_slot("body-cell-permission", render_permission_badge_slot())
            shared_jobs_table.add_slot("body-cell-cost", render_cost_slot())
            shared_jobs_table.add_slot("body-cell-actions", render_actions_slot_with_delete())
            shared_jobs_table.on("view-job", lambda e: ui.navigate.to(f"/job/{e.args}"))

            async def refresh_shared_jobs_table() -> None:
                await _refresh_shared_jobs(
                    current_user_id=current_user_id,
                    current_user_is_admin=current_user_is_admin,
                    view=shared_jobs,
                    busy_job_ids=lambda: job_manager.busy_job_ids(),
                )

            shared_jobs_table.on(
                "delete-job",
                lambda e: _show_delete_dialog(
                    job_id=e.args,
                    job_manager=job_manager,
                    on_changed=refresh_shared_jobs_table,
                ),
            )

    # NiceGUI sends an async page once it returns, or as soon as anything on it
    # waits for the browser, which every ui.timer does. Loading before the
    # timers exist puts the rows into the first HTML. require_auth bounds a
    # hung database.
    await refresh_my_jobs_table()
    await refresh_shared_jobs_table()
    session_checked_timer(5.0, refresh_my_jobs_table, current_user_id)
    session_checked_timer(5.0, refresh_shared_jobs_table, current_user_id)
