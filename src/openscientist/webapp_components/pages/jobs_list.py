"""Jobs list page."""

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from nicegui import ui
from sqlalchemy import ColumnElement, Select, SQLColumnExpression, String, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql import Subquery

from openscientist.admin_settings import costs_visible, hide_cost_amounts
from openscientist.auth import (
    can_current_user_start_jobs,
    get_current_user_id,
    is_current_user_admin,
    require_auth,
)
from openscientist.budget import format_spend, job_spends, owned_jobs_spend
from openscientist.database.models import Job, JobShare, User
from openscientist.database.models.finding import Finding
from openscientist.database.paging import count_rows
from openscientist.database.rls import set_current_user
from openscientist.database.search import contains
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
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
)
from openscientist.webapp_components.components.queue import queue_explanation
from openscientist.webapp_components.utils import session_checked_timer
from openscientist.webapp_components.utils.address import PageAddress

if TYPE_CHECKING:
    from openscientist.job_manager import JobManager

logger = logging.getLogger(__name__)

_QUESTION_CHARS = 500

#: The research question wraps and clamps to three lines, the Job ID and the
#: stat columns drop out under 640px, so the table never runs past a phone
#: screen. The question cell opens the job, which stands in for the Job ID
#: badge on narrow screens, and its tooltip carries the question as far as
#: the row holds it.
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


@dataclass(frozen=True)
class _ListedJob:
    """The columns of a job its table row shows, in ``_LISTED_COLUMNS`` order."""

    id: UUID
    question: str
    status: str
    error_message: str | None
    current_iteration: int
    max_iterations: int
    created_at: datetime
    is_public: bool


_LISTED_COLUMNS = (
    Job.id,
    func.substr(Job.research_question, 1, _QUESTION_CHARS).label("question"),
    Job.status,
    Job.error_message,
    Job.current_iteration,
    Job.max_iterations,
    Job.created_at,
    Job.is_public,
)


def _holding(search: str, *columns: SQLColumnExpression[str | None]) -> ColumnElement[bool]:
    return or_(*(contains(column, search) for column in columns))


def _owned_jobs(owner_id: UUID, search: str) -> Select[tuple[UUID]]:
    """The ids of the jobs ``owner_id`` owns whose ID, question or status
    holds ``search``, every one of them for the empty string."""
    matching = select(Job.id).where(Job.owner_id == owner_id)
    if search:
        matching = matching.where(
            _holding(search, Job.id.cast(String), Job.research_question, Job.status)
        )
    return matching


def _shared_jobs(user_id: UUID, search: str) -> Select[tuple[UUID]]:
    """The ids of the jobs shared with ``user_id`` whose ID, question, status
    or owner's name holds ``search``, every one of them for the empty string."""
    matching = (
        select(Job.id)
        .join(JobShare, Job.id == JobShare.job_id)
        .join(User, Job.owner_id == User.id)
        .where(JobShare.shared_with_user_id == user_id)
    )
    if search:
        matching = matching.where(
            _holding(search, Job.id.cast(String), Job.research_question, Job.status, User.name)
        )
    return matching


def _page(
    matching: Select[tuple[UUID]],
    newest: InstrumentedAttribute[datetime],
    offset: int,
    limit: int,
) -> Subquery:
    """The ids on one page of ``matching``, newest first. Sorting the bare ids
    leaves the long questions of every other job unread."""
    return matching.order_by(newest.desc(), Job.id).offset(offset).limit(limit).subquery()


async def _owned_page(
    session: AsyncSession, owner_id: UUID, search: str, offset: int, limit: int
) -> list[_ListedJob]:
    page = _page(_owned_jobs(owner_id, search), Job.created_at, offset, limit)
    result = await session.execute(
        select(*_LISTED_COLUMNS)
        .join(page, Job.id == page.c.id)
        .order_by(Job.created_at.desc(), Job.id)
    )
    return [_ListedJob(*row) for row in result]


async def _shared_page(
    session: AsyncSession, user_id: UUID, search: str, offset: int, limit: int
) -> list[tuple[_ListedJob, str, str]]:
    """One page of the jobs shared with ``user_id``, each with its owner's
    name and the permission the share grants."""
    page = _page(_shared_jobs(user_id, search), Job.updated_at, offset, limit)
    result = await session.execute(
        select(User.name, JobShare.permission_level, *_LISTED_COLUMNS)
        .select_from(Job)
        .join(page, Job.id == page.c.id)
        .join(JobShare, and_(JobShare.job_id == Job.id, JobShare.shared_with_user_id == user_id))
        .join(User, Job.owner_id == User.id)
        .order_by(Job.updated_at.desc(), Job.id)
    )
    return [(_ListedJob(*row[2:]), row[0], row[1]) for row in result]


async def _owned_status_counts(session: AsyncSession, owner_id: UUID) -> dict[str, int]:
    """How many jobs ``owner_id`` owns in each status."""
    result = await session.execute(
        select(Job.status, func.count()).where(Job.owner_id == owner_id).group_by(Job.status)
    )
    return {status: count for status, count in result.tuples()}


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


@dataclass
class _Badges:
    """The counters above the owned jobs table. The spend is summed again only
    once the status counts move, as they do whenever a job starts, ends or
    goes away, because the sum reads the user's whole cost ledger."""

    container: ui.element
    shown: dict[str, object] = field(default_factory=dict)
    spend: str | None = None
    spend_counts: Mapping[str, int] | None = None

    def needs_spend(self, status_counts: Mapping[str, int]) -> bool:
        """Whether the spend shown was summed at other status counts, or never."""
        return self.spend is None or status_counts != self.spend_counts

    def hide_spend(self) -> None:
        """Drop the spend at once, before the load that redraws the counters."""
        if self.spend is not None:
            self.spend = self.spend_counts = None
            self.shown = {}
            self.container.clear()

    def show(self, status_counts: dict[str, int], spend: float | None, show_costs: bool) -> None:
        """Show the counters, with ``spend`` when it was summed again, skipping
        the rebuild when what they show stays unchanged."""
        if not show_costs:
            self.spend = self.spend_counts = None
        elif spend is not None:
            self.spend, self.spend_counts = format_spend(spend), status_counts
        shown: dict[str, object] = {**status_counts, "total_cost": self.spend}
        if shown == self.shown:
            return
        self.shown = shown
        self.container.clear()
        with self.container:
            render_stat_badges(
                [
                    ("Total Jobs", sum(status_counts.values()), ""),
                    ("Running", status_counts.get(JobStatus.RUNNING.value, 0), "blue"),
                    ("Completed", status_counts.get(JobStatus.COMPLETED.value, 0), "green"),
                    *([("Total Cost", self.spend, "green")] if self.spend is not None else []),
                ]
            )


async def _queue_standings(
    jobs: Iterable[_ListedJob], busy_job_ids: Callable[[], Collection[str]]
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


def _job_cells(
    job: _ListedJob,
    findings_counts: Mapping[UUID, int],
    spends: Mapping[UUID, float],
    show_costs: bool,
    standings: Mapping[UUID, QueueStanding],
) -> dict[str, object]:
    """The cells the owned and the shared tables share."""
    return {
        "job_id": str(job.id),
        "question": job.question,
        "status": job.status,
        "error": (job.error_message if show_costs else hide_cost_amounts(job.error_message)) or "",
        "iterations": f"{completed_iterations(job.status, job.current_iteration)}/{job.max_iterations}",
        "findings": findings_counts.get(job.id, 0),
        **({"cost": format_spend(spends.get(job.id, 0.0))} if show_costs else {}),
        "created": job.created_at.isoformat()[:19],
        "is_public": job.is_public,
        **_queue_cells(standings.get(job.id), show_costs),
    }


def _owned_rows(
    jobs: Sequence[_ListedJob],
    findings_counts: Mapping[UUID, int],
    spends: Mapping[UUID, float],
    show_costs: bool = True,
    *,
    standings: Mapping[UUID, QueueStanding],
) -> list[dict[str, object]]:
    """Build owned-jobs table rows."""
    return [
        {
            **_job_cells(job, findings_counts, spends, show_costs, standings),
            "can_share": True,
            "can_delete": True,
        }
        for job in jobs
    ]


def _shared_rows(
    shared_jobs: Sequence[tuple[_ListedJob, str, str]],
    findings_counts: Mapping[UUID, int],
    current_user_is_admin: bool,
    spends: Mapping[UUID, float],
    show_costs: bool = True,
    *,
    standings: Mapping[UUID, QueueStanding],
) -> list[dict[str, object]]:
    """Build shared-jobs table rows."""
    return [
        {
            **_job_cells(job, findings_counts, spends, show_costs, standings),
            "owner": owner,
            "permission": permission,
            "can_share": False,
            "can_delete": current_user_is_admin,
        }
        for job, owner, permission in shared_jobs
    ]


def _show_cost_column(table: ui.table, columns: list[dict[str, str]], show_costs: bool) -> None:
    """Show or hide the cost column, taking the hidden amounts out of the rows
    already shown, so they leave the browser even when the next load fails."""
    if any(column["name"] == "cost" for column in table.columns) == show_costs:
        return
    table.columns = [column for column in columns if show_costs or column["name"] != "cost"]
    if not show_costs:
        for row in table.rows:
            row.pop("cost", None)
            row["error"] = hide_cost_amounts(row.get("error")) or ""
    table.update()


async def _load_owned_jobs(
    *,
    current_user_id: str,
    badges: _Badges,
    table: ui.table,
    busy_job_ids: Callable[[], Collection[str]],
    search: str,
    offset: int,
    limit: int,
) -> TablePage:
    """One page of the owned jobs, refreshing the counters above the table."""
    owner_id = UUID(current_user_id)
    show_costs = await costs_visible(is_current_user_admin())
    _show_cost_column(table, _OWNED_COLUMNS, show_costs)
    if not show_costs:
        badges.hide_spend()
    async with get_session_ctx() as session:
        await set_current_user(session, owner_id)
        status_counts = await _owned_status_counts(session, owner_id)
        if search:
            total = await count_rows(session, _owned_jobs(owner_id, search))
        else:
            total = sum(status_counts.values())
        jobs = await _owned_page(session, owner_id, search, offset, limit)
        job_ids = [job.id for job in jobs]
        findings_counts = await _batch_findings_counts(session, job_ids)
        spends = await job_spends(session, job_ids) if show_costs else {}
        spend = (
            await owned_jobs_spend(session, owner_id)
            if show_costs and badges.needs_spend(status_counts)
            else None
        )
    standings = await _queue_standings(jobs, busy_job_ids)
    badges.show(status_counts, spend, show_costs)
    return TablePage(
        _owned_rows(jobs, findings_counts, spends, show_costs, standings=standings),
        total,
        unsearched_total=sum(status_counts.values()),
    )


async def _load_shared_jobs(
    *,
    current_user_id: str,
    current_user_is_admin: bool,
    table: ui.table,
    busy_job_ids: Callable[[], Collection[str]],
    search: str,
    offset: int,
    limit: int,
) -> TablePage:
    """One page of the jobs shared with the user."""
    user_id = UUID(current_user_id)
    show_costs = await costs_visible(is_current_user_admin())
    _show_cost_column(table, _SHARED_COLUMNS, show_costs)
    # The owner's name is outside the recipient's RLS view.
    async with get_admin_session() as session:
        total = await count_rows(session, _shared_jobs(user_id, search))
        shared_jobs = await _shared_page(session, user_id, search, offset, limit)
        job_ids = [job.id for job, _, _ in shared_jobs]
        findings_counts = await _batch_findings_counts(session, job_ids)
    # The spend is the recipient's view of the ledger, so it reads on the
    # recipient's own RLS session.
    async with get_session_ctx() as session:
        await set_current_user(session, user_id)
        spends = await job_spends(session, job_ids) if show_costs else {}
    standings = await _queue_standings((job for job, _, _ in shared_jobs), busy_job_ids)
    rows = _shared_rows(
        shared_jobs, findings_counts, current_user_is_admin, spends, show_costs, standings=standings
    )
    return TablePage(rows, total)


def _setup_jobs_table(table: ui.table, *, extra_slots: Mapping[str, str]) -> None:
    """The look, the slots and the view event every jobs table shares."""
    table.classes("os-jobs-table")
    table.props(f"lang={DEFAULT_LANGUAGE}")
    table.add_slot("body-cell-job_id", render_job_id_slot())
    table.add_slot("body-cell-question", render_question_slot())
    table.add_slot("body-cell-status", render_status_cell_slot())
    for name, template in extra_slots.items():
        table.add_slot(name, template)
    table.add_slot("body-cell-cost", render_cost_slot())
    table.add_slot("body-cell-actions", render_actions_slot_with_delete())
    table.on("view-job", lambda e: ui.navigate.to(f"/job/{e.args}"))


def _render_empty_state(title: str, hint: str, *, new_job: bool, icon: str) -> None:
    """What a tab shows in place of its table while it has no jobs."""
    with ui.column().classes("w-full items-center gap-2 py-12"):
        ui.icon(icon, size="lg").classes("text-grey-5")
        ui.label(title).classes("text-h6")
        ui.label(hint).classes("text-grey-7")
        if new_job:
            ui.button("New job", icon="add", on_click=lambda: ui.navigate.to("/new"))


async def _show_share_dialog(job_id: str) -> None:
    """Open the share dialog when the caller owns the job the event names."""
    if await owned_job_for_caller(job_id, get_current_user_id()) is None:
        return
    dialog = render_share_dialog(job_id)
    await dialog.open()


async def _show_delete_dialog(
    *,
    job_id: str,
    job_manager: "JobManager",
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
    ui.page_title("Jobs - OpenScientist")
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
        badges = _Badges(ui.row().classes("grow"))
        render_feedback_button()

    with ui.tabs().classes("w-full") as tabs:
        my_jobs_tab = ui.tab("My Jobs", icon="work")
        shared_tab = ui.tab("Shared with me", icon="people")
    tabs.set_value(my_jobs_tab)
    address = PageAddress()
    address.keep_open_tab(tabs)

    def busy_job_ids() -> Collection[str]:
        return job_manager.busy_job_ids()

    with ui.tab_panels(tabs, value=tabs.value).classes("w-full"):
        with ui.tab_panel(my_jobs_tab):

            async def load_my_jobs(search: str, offset: int, limit: int) -> TablePage:
                return await _load_owned_jobs(
                    current_user_id=current_user_id,
                    badges=badges,
                    table=my_jobs.table,
                    busy_job_ids=busy_job_ids,
                    search=search,
                    offset=offset,
                    limit=limit,
                )

            def setup_my_jobs(table: ui.table) -> None:
                _setup_jobs_table(table, extra_slots={})
                table.on("share-job", lambda e: _show_share_dialog(e.args))
                table.on(
                    "delete-job",
                    lambda e: _show_delete_dialog(
                        job_id=e.args, job_manager=job_manager, on_changed=my_jobs.reload
                    ),
                )

            my_jobs = PagedTable(
                load_my_jobs,
                columns=_OWNED_COLUMNS,
                row_key="job_id",
                search_placeholder="Search your jobs by ID, question or status",
                empty=partial(
                    _render_empty_state,
                    "No jobs yet",
                    "Jobs you start show up here.",
                    new_job=is_configured and can_start_jobs,
                    icon="work_outline",
                ),
                error_message="Couldn't load your jobs. Retrying.",
                marker="owned-jobs",
                setup=setup_my_jobs,
                search=address.get("search"),
                on_search=partial(address.set, "search"),
            )

        with ui.tab_panel(shared_tab):

            async def load_shared_jobs(search: str, offset: int, limit: int) -> TablePage:
                return await _load_shared_jobs(
                    current_user_id=current_user_id,
                    current_user_is_admin=current_user_is_admin,
                    table=shared_jobs.table,
                    busy_job_ids=busy_job_ids,
                    search=search,
                    offset=offset,
                    limit=limit,
                )

            def setup_shared_jobs(table: ui.table) -> None:
                _setup_jobs_table(
                    table, extra_slots={"body-cell-permission": render_permission_badge_slot()}
                )
                table.on(
                    "delete-job",
                    lambda e: _show_delete_dialog(
                        job_id=e.args, job_manager=job_manager, on_changed=shared_jobs.reload
                    ),
                )

            shared_jobs = PagedTable(
                load_shared_jobs,
                columns=_SHARED_COLUMNS,
                row_key="job_id",
                search_placeholder="Search shared jobs by ID, question, owner or status",
                empty=partial(
                    _render_empty_state,
                    "Nothing shared with you yet",
                    "Jobs other people share with you show up here.",
                    new_job=False,
                    icon="people_outline",
                ),
                error_message="Couldn't load the shared jobs. Retrying.",
                marker="shared-jobs",
                setup=setup_shared_jobs,
                search=address.get("shared_search"),
                on_search=partial(address.set, "shared_search"),
            )

    # NiceGUI sends the page as soon as anything on it waits for the browser,
    # as every ui.timer does, and a timer's first tick runs once the browser
    # connects. The tables show their loading state until then, however slow
    # the database is.
    session_checked_timer(5.0, my_jobs.reload, current_user_id)
    session_checked_timer(5.0, shared_jobs.reload, current_user_id)
