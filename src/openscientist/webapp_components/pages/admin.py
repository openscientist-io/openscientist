"""Admin page for orphaned job management and container dashboard."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

from nicegui import app, ui
from nicegui.events import ValueChangeEventArguments
from sqlalchemy import Select, String, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.administrators import grant_admin, revoke_admin
from openscientist.admin.approvals import (
    APPROVAL_WINDOW,
    PendingSummary,
    UserFilter,
    account_count,
    admin_users_query,
    approval_status,
    approve_users,
    describe_wait,
    ordered_users,
    pending_summary,
    reject_users,
    remove_approvals,
    sign_in_providers,
    users_csv,
)
from openscientist.admin.orphan_jobs import (
    assign_orphaned_job,
    count_orphaned_jobs,
    list_orphaned_jobs,
)
from openscientist.auth.account import (
    AdministratorAccountError,
    lock_user_without_jobs,
    remove_user,
)
from openscientist.auth.fastapi_routes import _hash_token, generate_review_token
from openscientist.auth.middleware import get_current_user_id, require_admin, require_auth
from openscientist.budget import format_spend
from openscientist.database.models import Administrator, Job, ReviewToken, Session, User
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.settings import get_settings
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    FONTAWESOME_HEAD_HTML,
    container_status_color,
    counted,
    empty_on_open,
    format_uptime,
    icon_button_template,
    name_icon_button,
    render_dialog_actions,
    render_page_title,
    render_search_action,
    render_search_actions,
    render_stat_badges,
    render_user_name_slot,
)
from openscientist.webapp_components.components.dialogs import (
    change_each,
    open_confirm_dialog,
    render_dialog_title,
    render_row_names,
)
from openscientist.webapp_components.components.job_table import (
    render_job_id_slot,
    render_job_title_slot,
    render_status_cell_slot,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    TableSort,
    TickedAction,
    shown_from,
)
from openscientist.webapp_components.pages.billing import render_billing_panel
from openscientist.webapp_components.pages.datasets_panel import render_datasets_panel
from openscientist.webapp_components.pages.feedback_panel import render_feedback_panel
from openscientist.webapp_components.pages.queue_panel import render_queue_panel
from openscientist.webapp_components.pages.settings_panel import render_settings_panel
from openscientist.webapp_components.pages.usage_panel import render_usage_panel
from openscientist.webapp_components.utils import in_page_client, session_checked_timer
from openscientist.webapp_components.utils.address import PageAddress
from openscientist.webapp_components.utils.permissions import admin_access, admin_user_id

if TYPE_CHECKING:
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.utils.container_dashboard import (
        ContainerInfo,
        DashboardData,
        DashboardTotals,
        JobContainerGroup,
    )

logger = logging.getLogger(__name__)


async def set_user_priority_status(
    session: AsyncSession, user_id: UUID, is_priority: bool
) -> tuple[bool, str]:
    """Mark a user's queued jobs as starting ahead of other users' jobs, or not.

    Returns:
        Tuple of (success, message)
    """
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        return False, "User not found"
    if bool(user.is_priority) == is_priority:
        state = "already" if is_priority else "not"
        return False, f"User is {state} a priority user"
    user.is_priority = is_priority
    await session.commit()

    if is_priority:
        return True, "User is now a priority user"
    return True, "User is no longer a priority user"


@ui.page("/admin")
@require_auth
@require_admin
async def admin_page() -> None:
    """Admin page for managing orphaned jobs and user assignments."""
    ui.page_title("Admin - OpenScientist")
    # Before the page is sent, so the links go into the first HTML the
    # browser receives and the settings icons render without a flash.
    ui.add_head_html(FONTAWESOME_HEAD_HTML)
    page_user_id = get_current_user_id()
    assert page_user_id is not None
    render_navigator(active_page="admin")
    render_page_title("Admin")

    with ui.column().classes("w-full gap-0"):
        # Tabs for different admin functions
        with ui.tabs().props("outside-arrows").classes("w-full mb-4") as tabs:
            orphaned_tab = ui.tab("Orphaned Jobs", icon="work_off")
            users_tab = ui.tab("Users", icon="people")
            with users_tab:
                pending_badge = ui.badge(color="orange").props("floating")
                pending_badge.set_visibility(False)
            datasets_tab = ui.tab("Datasets", icon="dataset")
            feedback_tab = ui.tab("Feedback", icon="feedback")
            with feedback_tab:
                unread_badge = ui.badge(color="red").props("floating")
                unread_badge.set_visibility(False)
            review_tokens_tab = ui.tab("Review Tokens", icon="rate_review")
            containers_tab = ui.tab("Containers", icon="dns")
            queue_tab = ui.tab("Queue", icon="hourglass_top")
            billing_tab = ui.tab("Billing", icon="payments")
            usage_tab = ui.tab("Usage", icon="insights")
            settings_tab = ui.tab("Settings", icon="tune")

        tabs.set_value("Users")
        PageAddress().keep_open_tab(tabs)
        with ui.tab_panels(tabs, value=tabs.value).classes("w-full"):
            # Orphaned Jobs Panel (deferred, filled below)
            orphaned_panel = ui.tab_panel(orphaned_tab)

            def show_pending_count(count: int) -> None:
                pending_badge.set_text(str(count))
                pending_badge.set_visibility(count > 0)

            # Before any ui.timer, which would make NiceGUI send the page early.
            with ui.tab_panel(users_tab):
                await render_users_panel(show_pending_count)

            with orphaned_panel:
                ui.timer(0.1, render_orphaned_jobs_panel, once=True)

            # Datasets Panel (deferred)
            with ui.tab_panel(datasets_tab):
                ui.timer(0.1, render_datasets_panel, once=True)

            # Feedback Panel (deferred), whose loads keep the tab's unread count
            def show_unread(count: int) -> None:
                unread_badge.set_text(str(count))
                unread_badge.set_visibility(count > 0)

            with ui.tab_panel(feedback_tab):
                ui.timer(0.1, partial(render_feedback_panel, page_user_id, show_unread), once=True)

            # Review Tokens Panel (deferred)
            with ui.tab_panel(review_tokens_tab):
                ui.timer(0.1, render_review_tokens_panel, once=True)

            # Containers Panel (deferred)
            with ui.tab_panel(containers_tab):
                ui.timer(0.1, partial(render_containers_panel, page_user_id), once=True)

            # Queue Panel (deferred), refreshing itself while the page is open
            with ui.tab_panel(queue_tab):
                ui.timer(0.1, partial(render_queue_panel, page_user_id), once=True)

            # Billing Panel (deferred)
            with ui.tab_panel(billing_tab):
                ui.timer(0.1, render_billing_panel, once=True)

            # Usage Panel (deferred), refreshing itself while the page is open
            with ui.tab_panel(usage_tab):
                ui.timer(0.1, partial(render_usage_panel, page_user_id), once=True)

            # Settings Panel (deferred)
            with ui.tab_panel(settings_tab):
                ui.timer(0.1, render_settings_panel, once=True)


_ORPHANED_JOB_COLUMNS = [
    {"name": "id", "label": "Job ID", "field": "id", "align": "left", **shown_from("tablet")},
    {
        "name": "title",
        "label": "Title",
        "field": "title",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {
        "name": "created_at",
        "label": "Created",
        "field": "created_at",
        "align": "left",
        **shown_from("tablet"),
    },
]


def _orphaned_job_rows(jobs: list[Job]) -> list[dict[str, Any]]:
    return [
        {
            "id": "..." + str(job.id)[-8:],
            "full_id": str(job.id),
            "title": (
                job.research_question[:50] + ("..." if len(job.research_question) > 50 else "")
            ),
            "status": job.status,
            "created_at": job.created_at.strftime("%Y-%m-%d %H:%M") if job.created_at else "N/A",
        }
        for job in jobs
    ]


def _setup_orphaned_jobs_table(table: ui.table) -> None:
    table.add_slot("body-cell-id", render_job_id_slot(field_name="full_id"))
    table.add_slot("body-cell-title", render_job_title_slot("title", job_id_field="full_id"))


def orphaned_jobs_table() -> PagedTable:
    """The orphaned jobs matching the text in the search box, a page at a time."""

    async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
        access = await admin_access()
        if access is None:
            return None
        async with access.session() as session:
            jobs = await list_orphaned_jobs(
                session, search_query=search, offset=offset, limit=limit
            )
            total = await count_orphaned_jobs(session, search_query=search)
        return TablePage(_orphaned_job_rows(jobs), total)

    async def assigned() -> None:
        jobs.clear_selection()
        await jobs.reload()

    with render_search_actions() as actions:
        assign_button = TickedAction(
            "assign-jobs",
            "person_add",
            "primary",
            "Assign the ticked jobs to a user",
            lambda ticked: show_assign_dialog(ticked, assigned),
        )
    jobs = PagedTable(
        load_page,
        columns=_ORPHANED_JOB_COLUMNS,
        row_key="full_id",
        search_placeholder="Search orphaned jobs by ID or question",
        empty="No orphaned jobs found.",
        error_message="Error loading jobs. Check server logs for details.",
        marker="orphaned-jobs",
        setup=_setup_orphaned_jobs_table,
        dense=True,
        selection="multiple",
        row_name="title",
        ticked_actions=[assign_button],
        beside_search=actions,
    )
    return jobs


async def render_orphaned_jobs_panel() -> None:
    """Render the orphaned jobs management panel."""
    await orphaned_jobs_table().reload()


_ASSIGNEE_COLUMNS: list[dict[str, Any]] = [
    {
        "name": "name",
        "label": "Name",
        "field": "name",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {
        "name": "email",
        "label": "Email",
        "field": "email",
        "align": "left",
        **shown_from("tablet", wraps=True),
    },
]


def assignee_table(on_pick: Callable[[bool], object]) -> PagedTable:
    """The users orphaned jobs may go to, a page at a time with one tickable,
    telling ``on_pick`` whether one is."""

    async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
        access = await admin_access()
        if access is None:
            return None
        listed = admin_users_query(search, "all")
        async with access.session() as session:
            total = await count_rows(session, listed)
            page = await session.scalars(
                ordered_users(listed, "name", False).offset(offset).limit(limit)
            )
            rows: list[dict[str, Any]] = [
                {"id": str(user.id), "name": user.name, "email": user.email} for user in page
            ]
        return TablePage(rows, total)

    def setup(table: ui.table) -> None:
        table.add_slot("body-cell-name", render_user_name_slot())
        table.on_select(lambda event: on_pick(bool(event.selection)))

    return PagedTable(
        load_page,
        columns=_ASSIGNEE_COLUMNS,
        row_key="id",
        search_placeholder="Search users by name or email",
        empty="No user to assign the jobs to.",
        error_message="Error loading users. Check server logs for details.",
        marker="assignees",
        setup=setup,
        dense=True,
        selection="single",
    )


async def show_assign_dialog(
    job_ids: list[str], on_assigned: Callable[[], Awaitable[None]]
) -> None:
    """Ask for the user the jobs among ``job_ids`` that are still orphaned go to."""
    access = await admin_access()
    if access is None:
        return
    async with access.session() as session:
        found = await session.scalars(
            select(Job)
            .where(Job.owner_id.is_(None), Job.id.cast(String).in_(job_ids))
            .order_by(Job.created_at.desc(), Job.id)
        )
        questions = {job.id: job.research_question for job in found}
    if not questions:
        await on_assigned()
        return

    async def assign() -> None:
        [user] = users.selected
        dialog.close()
        await _assign_jobs(questions, UUID(str(user["id"])), str(user["name"]), on_assigned)

    one = len(questions) == 1
    with ui.dialog() as dialog, ui.card().classes("w-[640px] max-w-full"):
        render_dialog_title(dialog, "Assign job" if one else "Assign jobs").classes(
            "text-lg font-bold"
        )
        ui.label(
            "Assign this job to a user."
            if one
            else f"Assign these {counted(len(questions), 'job')} to one user."
        )
        render_row_names(list(questions.values()))
        users = assignee_table(lambda picked: assign_button.set_enabled(picked))
        assign_button = render_dialog_actions(
            on_confirm=assign, on_cancel=dialog.close, confirm_label="Assign"
        ).mark("confirm-assign")
        assign_button.disable()
    dialog.open()
    await users.show_first_page()


@in_page_client
async def _assign_jobs(
    questions: dict[UUID, str],
    user_id: UUID,
    user_name: str,
    on_assigned: Callable[[], Awaitable[None]],
) -> None:
    """Assign the jobs in ``questions``, their research questions by id, once
    the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return

    async def assign(job_id: UUID) -> bool:
        async with access.session() as session:
            return (await assign_orphaned_job(session, job_id, user_id)).ok

    await change_each(
        questions,
        assign,
        done=lambda count: f"Assigned {counted(count, 'job')} to {user_name}",
        undone="Could not assign",
    )
    await on_assigned()


async def delete_user(
    session: AsyncSession, user_id: UUID, job_manager: "JobManager"
) -> tuple[bool, str]:
    """
    Delete a user and their jobs from the system.

    Args:
        session: Admin database session
        user_id: User to delete
        job_manager: Cancels and deletes the user's jobs

    Returns:
        Tuple of (success, message)
    """
    current_user_id: str | None = None
    try:
        current_user_id = get_current_user_id()
    except (RuntimeError, AssertionError, AttributeError):
        logger.debug("Current user ID unavailable during delete", exc_info=True)

    if current_user_id == str(user_id):
        return False, "You cannot delete your own account"

    try:
        user = await lock_user_without_jobs(session, user_id, job_manager)
    except AdministratorAccountError:
        return False, "Remove an administrator's admin rights before deleting their account"

    if not user:
        return False, "User not found"

    await remove_user(session, user)
    await session.commit()

    return True, "User deleted successfully"


async def revoke_review_token(session: AsyncSession, token_id: UUID) -> tuple[bool, str]:
    """Revoke a review token and disable the reviewer it redeemed."""
    result = await session.execute(select(ReviewToken).where(ReviewToken.id == token_id))
    review_token = result.scalar_one_or_none()
    if not review_token:
        return False, "Token not found"
    review_token.is_active = False
    if review_token.redeemed_by_id is not None:
        await session.execute(
            update(User).where(User.id == review_token.redeemed_by_id).values(is_active=False)
        )
        await session.execute(delete(Session).where(Session.user_id == review_token.redeemed_by_id))
    await session.commit()
    return True, "Token revoked"


def _get_admin_current_user_id() -> str | None:
    try:
        return get_current_user_id()
    except (RuntimeError, AssertionError, AttributeError):
        logger.debug(
            "Current user ID unavailable while loading users table",
            exc_info=True,
        )
        return None


def _admin_users_columns() -> list[dict[str, Any]]:
    return [
        {
            "name": "name",
            "label": "Name",
            "field": "name",
            "align": "left",
            "sortable": True,
            **shown_from("phone", wraps=True),
        },
        {
            "name": "email",
            "label": "Email",
            "field": "email",
            "align": "left",
            "sortable": True,
            **shown_from("tablet", wraps=True),
        },
        {
            "name": "providers",
            "label": "Signs in with",
            "field": "providers",
            "align": "left",
            "sortable": True,
            **shown_from("desktop"),
        },
        {
            "name": "created_at",
            "label": "Joined",
            "field": "created_at",
            "align": "left",
            "sortable": True,
            **shown_from("laptop"),
        },
        {
            "name": "waiting",
            "label": "Waiting",
            "field": "waiting",
            "align": "left",
            "sortable": True,
            **shown_from("laptop"),
        },
        {
            "name": "job_count",
            "label": "Jobs",
            "field": "job_count",
            "align": "center",
            "sortable": True,
            **shown_from("tablet"),
        },
        {
            "name": "approval_status",
            "label": "Approval",
            "field": "approval_status",
            "align": "center",
        },
        {
            "name": "is_priority",
            "label": "Priority",
            "field": "is_priority",
            "align": "center",
            "sortable": True,
            **shown_from("tablet"),
        },
        {
            "name": "is_admin",
            "label": "Admin",
            "field": "is_admin",
            "align": "center",
            "sortable": True,
            **shown_from("tablet"),
        },
    ]


# The icon and colour of each approval status.
_APPROVAL_ICONS = {
    "Pending": ("hourglass_empty", "warning"),
    "Approved": ("check", "positive"),
    "Rejected": ("block", "negative"),
}


async def _build_admin_user_rows(
    session: AsyncSession, users: list[User], now: datetime
) -> list[dict[str, object]]:
    # Single aggregated query instead of N+1 per-user queries
    user_ids = [u.id for u in users]
    stmt = (
        select(Job.owner_id, func.count(Job.id))
        .where(Job.owner_id.in_(user_ids))
        .group_by(Job.owner_id)
    )
    result = await session.execute(stmt)
    job_counts: dict[Any, int] = dict(result.tuples().all())
    admins = set(
        (
            await session.execute(
                select(Administrator.user_id).where(Administrator.user_id.in_(user_ids))
            )
        ).scalars()
    )
    providers = await sign_in_providers(session, user_ids)

    def waits(user: User) -> bool:
        return approval_status(user) == "Pending" and user.is_active and user.id not in admins

    return [
        {
            "id": str(user.id),
            "name": user.name or "N/A",
            "email": user.email,
            "providers": ", ".join(providers[user.id]) or "None",
            "created_at": user.created_at.strftime("%Y-%m-%d %H:%M"),
            "waiting": describe_wait(now - user.waiting_since) if waits(user) else "",
            "job_count": job_counts.get(user.id, 0),
            "approval_status": approval_status(user),
            "approval_icon": _APPROVAL_ICONS[approval_status(user)][0],
            "approval_color": _APPROVAL_ICONS[approval_status(user)][1],
            "is_approved": bool(user.is_approved),
            "is_rejected": user.rejected_at is not None,
            "is_priority": bool(user.is_priority),
            "is_admin": user.id in admins,
        }
        for user in users
    ]


async def _change_priority(
    user_id: UUID, is_priority: bool, on_changed: Callable[[], Awaitable[None]]
) -> None:
    """Change the priority of ``user_id`` once the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return
    try:
        async with access.session() as session:
            success, message = await set_user_priority_status(
                session, user_id, is_priority=is_priority
            )
    except Exception as ex:
        logger.error("Error setting priority of user %s: %s", user_id, ex, exc_info=True)
        ui.notify("Failed to change the user's priority. Check server logs.", color="negative")
        return
    ui.notify(message, color="positive" if success else "info")
    if success:
        await on_changed()


def _event_user(event: Any) -> tuple[UUID, str] | None:
    """The user a table event names and their name, or None after telling the
    admin the event names no valid user."""
    try:
        return UUID(event.args.get("id")), event.args.get("name") or "this user"
    except (TypeError, ValueError):
        ui.notify("Invalid user selection", color="negative")
        return None


def _flag_slot(flag: str, *, on: tuple[str, str], off: tuple[str, str]) -> str:
    """A check or a cross for ``flag``, a click on it emitting the event and the
    tooltip of ``on`` when set or of ``off`` when not."""
    (on_event, on_tooltip), (off_event, off_tooltip) = on, off
    button = icon_button_template(
        f"""flat round dense size="sm"
            :icon="props.row.{flag} ? 'check' : 'close'"
            :color="props.row.{flag} ? 'positive' : 'grey-5'"
            @click="$parent.$emit(props.row.{flag} ? '{on_event}' : '{off_event}', props.row)" """,
        f"props.row.{flag} ? '{on_tooltip}' : '{off_tooltip}'",
    )
    return f"""
        <q-td :props="props">{button}</q-td>
    """


def _setup_admin_users_table(
    users_table: ui.table, reload_users: Callable[[], Awaitable[None]]
) -> None:
    users_table.add_slot(
        "body-cell-approval_status",
        '<q-td :props="props">'
        + icon_button_template(
            """flat round dense size="sm"
                :icon="props.row.approval_icon"
                :color="props.row.approval_color"
                @click="$parent.$emit('approval', props.row)" """,
            "props.row.approval_status",
        )
        + "</q-td>",
    )
    users_table.add_slot(
        "body-cell-is_priority",
        _flag_slot(
            "is_priority",
            on=("deprioritise-user", "Priority user"),
            off=("prioritise-user", "Normal user"),
        ),
    )
    users_table.add_slot(
        "body-cell-is_admin",
        _flag_slot("is_admin", on=("revoke-admin", "Admin"), off=("grant-admin", "Not an admin")),
    )

    def open_approval_dialog(event: Any) -> None:
        if (user := _event_user(event)) is not None:
            _open_approval_dialog(
                user_id=user[0],
                user_name=user[1],
                status=str(event.args.get("approval_status")),
                on_changed=reload_users,
            )

    async def open_priority_dialog(event: Any, make: bool) -> None:
        if (user := _event_user(event)) is None:
            return
        user_id, user_name = user
        if make:
            title, question = "Make Priority User", f'Make "{user_name}" a priority user?'
            detail = "Their queued jobs start ahead of other users' jobs."
        else:
            title, question = "Remove Priority", f'Remove the priority of "{user_name}"?'
            detail = "Their queued jobs wait their turn like other users' jobs."
        open_confirm_dialog(
            title=title,
            question=question,
            detail=detail,
            confirm_label="Make priority" if make else "Remove priority",
            confirm_props="color=purple" if make else "color=negative",
            run=partial(_change_priority, user_id, make, reload_users),
        )

    def open_admin_rights_dialog(event: Any, grant: bool) -> None:
        if (user := _event_user(event)) is not None:
            _open_admin_rights_dialog(
                user_id=user[0], user_name=user[1], grant=grant, on_changed=reload_users
            )

    users_table.on("approval", open_approval_dialog)
    users_table.on("prioritise-user", partial(open_priority_dialog, make=True))
    users_table.on("deprioritise-user", partial(open_priority_dialog, make=False))
    users_table.on("grant-admin", partial(open_admin_rights_dialog, grant=True))
    users_table.on("revoke-admin", partial(open_admin_rights_dialog, grant=False))


# The changes the approval dialog offers for each status, as label, change and colour.
_APPROVAL_CHOICES: dict[str, tuple[str, list[tuple[str, Any, str]]]] = {
    "Pending": (
        "This account is waiting for approval.",
        [("Reject", reject_users, "negative"), ("Approve", approve_users, "positive")],
    ),
    "Approved": (
        "This account is approved.",
        [("Reject", reject_users, "negative"), ("Remove approval", remove_approvals, "warning")],
    ),
    "Rejected": (
        "An admin rejected this account, so it cannot sign in.",
        [("Approve", approve_users, "positive")],
    ),
}


def _open_approval_dialog(
    *, user_id: UUID, user_name: str, status: str, on_changed: Callable[[], Awaitable[None]]
) -> None:
    """Offer the approval changes that apply to ``user_id`` in ``status``."""
    state, choices = _APPROVAL_CHOICES[status]

    async def choose(change: Callable[[UUID, list[UUID]], Awaitable[tuple[bool, str]]]) -> None:
        dialog.close()
        await _change_ticked(change, [user_id], on_changed)

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        render_dialog_title(dialog, f'Approval of "{user_name}"').classes("text-lg font-bold mb-2")
        ui.label(state).classes("text-sm text-gray-600 mb-4")
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            for label, change, color in choices:
                ui.button(label, on_click=partial(choose, change)).props(f"color={color}")
    dialog.open()


def _open_admin_rights_dialog(
    *,
    user_id: UUID,
    user_name: str,
    grant: bool,
    on_changed: Callable[[], Awaitable[None]],
) -> None:
    """Open the confirmation dialog for granting or removing a user's admin rights."""

    async def do_change() -> None:
        await _confirm_admin_rights(user_id, grant=grant, dialog=dialog, on_changed=on_changed)

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        if grant:
            render_dialog_title(dialog, "Make Admin").classes("text-lg font-bold mb-2")
            ui.label(f'Make "{user_name}" an admin?').classes("mb-2")
            ui.label(
                "Admins get this whole Admin page, including users, settings and other admins."
            ).classes("text-sm text-gray-600 mb-4")
        else:
            render_dialog_title(dialog, "Remove Admin").classes("text-lg font-bold mb-2")
            ui.label(f'Remove the admin rights of "{user_name}"?').classes("mb-4")
        render_dialog_actions(
            on_confirm=do_change,
            on_cancel=dialog.close,
            confirm_label="Make admin" if grant else "Remove admin",
            confirm_props="color=primary" if grant else "color=negative",
        )
    dialog.open()


@in_page_client
async def _confirm_admin_rights(
    user_id: UUID,
    *,
    grant: bool,
    dialog: ui.dialog,
    on_changed: Callable[[], Awaitable[None]],
) -> None:
    """Grant or remove admin rights on the caller's own session, which Postgres checks."""
    actor_id = await admin_user_id()
    if actor_id is None:
        return
    try:
        change = grant_admin if grant else revoke_admin
        success, message = await change(actor_id, user_id)
    except Exception as ex:
        logger.error("Error changing admin rights of user %s: %s", user_id, ex, exc_info=True)
        ui.notify("Failed to change admin rights. Check server logs.", color="negative")
        return
    if success and not grant:
        await _stop_dataset_runs_of(
            user_id,
            "Stopped because its user is no longer an admin and has no access to a dataset it uses",
        )
    ui.notify(message, color="positive" if success else "negative")
    dialog.close()
    if success:
        await on_changed()


async def _stop_dataset_runs_of(user_id: UUID, reason: str) -> None:
    """Stop the runs of ``user_id`` mounting a dataset RLS no longer shows them."""
    from openscientist.web_app import get_job_manager

    try:
        await get_job_manager().stop_dataset_runs(reason, user_id=user_id)
    except Exception:
        logger.exception("Failed to stop the dataset runs of user %s", user_id)


_USER_FILTERS: dict[UserFilter, str] = {
    "all": "All",
    "pending": "Pending",
    "approved": "Approved",
    "rejected": "Rejected",
}


def _default_user_sort(status: UserFilter) -> TableSort:
    """The longest wait first among pending accounts, the newest sign-up first elsewhere."""
    if status == "pending":
        return TableSort("waiting", descending=True)
    return TableSort("created_at", descending=True)


def _current_user_uuid(current_user_id: str | None) -> UUID | None:
    return UUID(current_user_id) if current_user_id else None


async def _admin_user_page(
    session: AsyncSession,
    current_user_id: str | None,
    *,
    search: str,
    offset: int,
    limit: int,
    status: UserFilter = "all",
    sort: TableSort | None = None,
) -> TablePage:
    """One page of the users in ``status`` in the order ``sort``, without the
    admin viewing it."""
    sort = sort or _default_user_sort(status)
    listed = admin_users_query(search, status, exclude=_current_user_uuid(current_user_id))
    total = await count_rows(session, listed)
    page = await session.scalars(
        ordered_users(listed, sort.column, sort.descending).offset(offset).limit(limit)
    )
    rows = await _build_admin_user_rows(session, list(page), datetime.now(UTC))
    return TablePage(rows, total)


def pending_summary_text(summary: PendingSummary, now: datetime) -> str:
    """The pending accounts and the recent approval wait, in sentences."""
    if summary.count == 0 or summary.longest_waiting_since is None:
        waiting = "No account is waiting for approval."
    else:
        accounts = "1 account is" if summary.count == 1 else f"{summary.count} accounts are"
        longest = describe_wait(now - summary.longest_waiting_since)
        waiting = f"{accounts} waiting for approval, the longest for {longest}."
    days = APPROVAL_WINDOW.days
    if summary.wait.median is None:
        return (
            f"{waiting} Too few accounts were approved by an admin in the last {days} days "
            "to tell the usual wait."
        )
    return (
        f"{waiting} The {summary.wait.approvals} accounts approved by an admin in the last "
        f"{days} days waited {describe_wait(summary.wait.median)} at the median."
    )


async def _emails_of(session: AsyncSession, user_ids: list[UUID]) -> dict[UUID, str]:
    """The emails of those of ``user_ids`` that still exist, in order."""
    found = await session.execute(
        select(User.id, User.email).where(User.id.in_(user_ids)).order_by(User.email)
    )
    return dict(found.tuples().all())


async def _emails_for_admin(user_ids: list[UUID]) -> dict[UUID, str] | None:
    """``_emails_of`` once the caller's admin session survives a re-check, or
    None after telling the admin why the emails could not be read."""
    access = await admin_access()
    if access is None:
        return None
    try:
        async with access.session() as session:
            return await _emails_of(session, user_ids)
    except Exception as ex:
        logger.error("Error reading the emails of users %s: %s", user_ids, ex, exc_info=True)
        ui.notify("Failed to read the accounts. Check server logs.", color="negative")
        return None


async def _delete_users(user_ids: list[UUID], on_deleted: Callable[[], Awaitable[None]]) -> None:
    """Delete ``user_ids`` and their jobs once the caller's admin session survives
    a re-check, telling the admin how many went and why any stayed."""
    from openscientist.web_app import get_job_manager

    access = await admin_access()
    if access is None:
        return
    deleted: list[UUID] = []
    refusals: list[str] = []
    try:
        async with access.session() as session:
            for user_id in user_ids:
                success, message = await delete_user(session, user_id, get_job_manager())
                if success:
                    deleted.append(user_id)
                else:
                    refusals.append(message)
    except Exception as ex:
        logger.error("Error deleting users %s: %s", user_ids, ex, exc_info=True)
        ui.notify("Failed to delete users. Check server logs.", color="negative")
        if deleted:
            await on_deleted()
        return
    finally:
        for user_id in deleted:
            await _stop_dataset_runs_of(user_id, "Stopped because its user was deleted")
    summary = [f"Deleted {account_count(len(deleted))}"] if deleted else []
    ui.notify(". ".join(summary + refusals[:1]), color="positive" if deleted else "negative")
    if deleted:
        await on_deleted()


async def _change_ticked(
    change: Callable[[UUID, list[UUID]], Awaitable[tuple[bool, str]]],
    user_ids: list[UUID],
    on_changed: Callable[[], Awaitable[None]],
) -> None:
    """Apply ``change`` to ``user_ids`` on the caller's own session, which Postgres checks."""
    actor_id = await admin_user_id()
    if actor_id is None:
        return
    try:
        success, message = await change(actor_id, user_ids)
    except Exception as ex:
        logger.error("Error changing the approval of users %s: %s", user_ids, ex, exc_info=True)
        ui.notify("Failed to change the approval. Check server logs.", color="negative")
        return
    ui.notify(message, color="positive" if success else "info")
    if success:
        await on_changed()


async def _export_users_csv(
    current_user_id: str | None,
    status: UserFilter,
    search: str,
    sort: TableSort,
    ticked: list[UUID],
) -> None:
    """Download the ticked users, or every user the filter and search show,
    as CSV in the table's order."""
    access = await admin_access()
    if access is None:
        return
    if ticked:
        listed = admin_users_query("", "all").where(User.id.in_(ticked))
        name = "selected"
    else:
        listed = admin_users_query(search, status, exclude=_current_user_uuid(current_user_id))
        name = status
    try:
        async with access.session() as session:
            text = await users_csv(session, ordered_users(listed, sort.column, sort.descending))
    except Exception as ex:
        logger.error("Error exporting users: %s", ex, exc_info=True)
        ui.notify("Failed to export users. Check server logs.", color="negative")
        return
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    # The byte order mark makes spreadsheets read the names as UTF-8.
    ui.download.content(
        text.encode("utf-8-sig"), f"openscientist-users-{name}-{day}.csv", "text/csv"
    )


async def render_users_panel(
    show_pending_count: Callable[[int], None] | None = None,
    *,
    status: UserFilter = "all",
) -> None:
    """Render the users table, opening on ``status``, with approval, removal
    of approval, rejection and CSV export of the ticked accounts."""
    current_user_id = _get_admin_current_user_id()
    shown: list[UserFilter] = [status]

    async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
        access = await admin_access()
        if access is None:
            return None
        now = datetime.now(UTC)
        async with access.session() as session:
            page = await _admin_user_page(
                session,
                current_user_id,
                search=search,
                offset=offset,
                limit=limit,
                status=shown[0],
                sort=users.sort,
            )
            summary = await pending_summary(session, now)
        summary_label.set_text(pending_summary_text(summary, now))
        if show_pending_count is not None:
            show_pending_count(summary.count)
        return page

    async def changed() -> None:
        users.clear_selection()
        await users.reload()

    async def approve_ticked(ticked: list[str]) -> None:
        await _change_ticked(approve_users, [UUID(key) for key in ticked], changed)

    def remove_ticked(ticked: list[str]) -> None:
        user_ids = [UUID(key) for key in ticked]
        open_confirm_dialog(
            title="Remove Approval",
            question=f"Return {account_count(len(user_ids))} to pending?",
            detail="They can still sign in but cannot start jobs until an admin approves "
            "them again, and approval by email domain no longer applies to them.",
            confirm_label=f"Return {account_count(len(user_ids))} to pending",
            run=partial(_change_ticked, remove_approvals, user_ids, changed),
        )

    def reject_ticked(ticked: list[str]) -> None:
        user_ids = [UUID(key) for key in ticked]
        open_confirm_dialog(
            title="Reject Accounts",
            question=f"Reject {account_count(len(user_ids))}?",
            detail="They are signed out and cannot sign in until an admin approves them "
            "from the Rejected list. Admins among them lose their admin rights.",
            confirm_label=f"Reject {account_count(len(user_ids))}",
            run=partial(_change_ticked, reject_users, user_ids, changed),
        )

    async def delete_ticked(ticked: list[str]) -> None:
        emails = await _emails_for_admin([UUID(key) for key in ticked])
        if emails is None:
            return
        if not emails:
            await changed()
            return
        one = len(emails) == 1
        open_confirm_dialog(
            title="Delete account" if one else "Delete accounts",
            question=f"Delete {account_count(len(emails))}?",
            items=list(emails.values()),
            detail=f"This deletes the {'account and all its' if one else 'accounts and all their'} "
            "jobs, with their reports, findings, chats and files, for everyone who can see them. "
            "This cannot be undone.",
            confirm_label=f"Delete {account_count(len(emails))}",
            run=partial(_delete_users, list(emails), changed),
            typed=next(iter(emails.values())) if one else str(len(emails)),
        )

    async def export_ticked(ticked: list[str]) -> None:
        await _export_users_csv(
            current_user_id,
            shown[0],
            users.search_text,
            users.sort or _default_user_sort(shown[0]),
            [UUID(key) for key in ticked],
        )

    async def show_filter(event: ValueChangeEventArguments) -> None:
        shown[0] = event.value
        users.clear_selection()
        await users.reorder(_default_user_sort(shown[0]))

    with ui.column().classes("w-full gap-4"):
        summary_label = ui.label().classes("text-sm text-gray-700")
        with ui.row().classes("flex-1 items-center justify-between gap-2") as beside_search:
            ui.toggle(dict(_USER_FILTERS), value=status, on_change=show_filter).props(
                'dense no-caps padding="0 12px"'
            ).classes("h-10 border border-black/25")
            with ui.row().classes("items-center gap-2"):
                approve_button = TickedAction(
                    "approve-ticked",
                    "done_all",
                    "positive",
                    "Approve the ticked accounts",
                    approve_ticked,
                    applies=lambda row: not row["is_approved"],
                )
                remove_button = TickedAction(
                    "remove-ticked",
                    "remove_circle",
                    "warning",
                    "Return the ticked approved accounts to pending",
                    remove_ticked,
                    applies=lambda row: bool(row["is_approved"]),
                )
                reject_button = TickedAction(
                    "reject-ticked",
                    "block",
                    "negative",
                    "Reject the ticked accounts, which then cannot sign in",
                    reject_ticked,
                    applies=lambda row: not row["is_rejected"],
                )
                delete_button = TickedAction(
                    "delete-ticked",
                    "delete",
                    "negative",
                    "Delete the ticked users",
                    delete_ticked,
                )
                export_button = TickedAction(
                    "export-csv",
                    "download",
                    "primary",
                    "Download the ticked users, or every user listed, as CSV",
                    export_ticked,
                    always_enabled=True,
                )
        users = PagedTable(
            load_page,
            columns=_admin_users_columns(),
            row_key="id",
            search_placeholder="Search users by name, email or domain",
            empty="No user has this approval status.",
            error_message="Error loading users. Check server logs for details.",
            setup=partial(_setup_admin_users_table, reload_users=changed),
            dense=True,
            selection="multiple",
            ticked_actions=[
                approve_button,
                remove_button,
                reject_button,
                delete_button,
                export_button,
            ],
            beside_search=beside_search,
            sort=_default_user_sort(status),
        )
    await users.reload()


async def render_containers_panel(page_user_id: str) -> None:
    """Render the real-time container dashboard panel. Every tick rechecks the
    caller's admin rights, and the first tick without them stops the timer."""
    from openscientist.webapp_components.utils.container_dashboard import (
        collect_dashboard_data,
    )

    access = await admin_access()
    if access is None:
        return
    dashboard = _ContainersDashboard(_dashboard_view(await collect_dashboard_data(access)))
    await dashboard.show_first_pages()

    async def guarded_refresh() -> None:
        tick_access = await admin_access()
        if tick_access is None:
            timer.deactivate()
            return
        await dashboard.show(_dashboard_view(await collect_dashboard_data(tick_access)))

    timer = session_checked_timer(3.0, guarded_refresh, page_user_id)


_CONTAINER_LINES_SLOT = r"""
<q-td :props="props">
  <div v-for="c in props.value" :key="c.name" class="q-py-xs">
    <div class="row items-center no-wrap q-gutter-x-sm">
      <q-icon :name="c.icon" size="xs" color="grey-7" />
      <span class="text-xs font-mono text-grey-9">{{ c.name }}</span>
    </div>
    <div class="row items-center q-gutter-x-sm">
      <q-badge :color="c.status_color" :label="c.status" class="px-2 py-1" />
      <span v-if="c.uptime" class="text-xs text-grey-7">{{ c.uptime }}</span>
      <div v-if="c.memory" class="w-25">
        <q-linear-progress :value="c.memory.fill" size="8px" :color="c.memory.colour" />
        <div class="text-xs text-grey-6">{{ c.memory.label }}</div>
      </div>
      <span v-if="c.cpu" class="text-xs text-grey-7">{{ c.cpu }}</span>
    </div>
  </div>
  <span v-if="!props.value.length" class="text-xs text-grey-6">No containers</span>
</q-td>
"""

_SPEND_SLOT = r"""
<q-td :props="props">
  <q-badge color="green" text-color="white" :label="props.value" class="px-1.5 py-0.5" />
</q-td>
"""

_DASHBOARD_JOB_COLUMNS: list[dict[str, Any]] = [
    {
        "name": "job_id",
        "label": "Job ID",
        "field": "job_id",
        "align": "left",
        **shown_from("laptop"),
    },
    {
        "name": "title",
        "label": "Question",
        "field": "title",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {"name": "status", "label": "Status", "field": "status", "align": "center"},
    {
        "name": "spend",
        "label": "Spend",
        "field": "spend",
        "align": "center",
        **shown_from("laptop"),
    },
    {
        "name": "iteration",
        "label": "Iteration",
        "field": "iteration",
        "align": "left",
        **shown_from("desktop"),
    },
    {
        "name": "owner",
        "label": "Owner",
        "field": "owner",
        "align": "left",
        **shown_from("tablet", wraps=True),
    },
    {
        "name": "containers",
        "label": "Containers",
        "field": "containers",
        "align": "left",
        **shown_from("tablet"),
    },
]

_DASHBOARD_ORPHAN_COLUMNS: list[dict[str, Any]] = [
    {
        "name": "containers",
        "label": "Container",
        "field": "containers",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
]

_ORPHANS_EXPANDED_KEY = "admin_orphan_containers_expanded"


def _container_cell(row: ContainerRowView, icon: str) -> dict[str, Any]:
    """One container line of a dashboard row, as its slot reads it."""
    memory = row.memory
    return {
        "icon": icon,
        "name": row.name,
        "status": row.status,
        "status_color": container_status_color(row.status),
        "uptime": row.uptime,
        "memory": None
        if memory is None
        else {"fill": memory.fill, "colour": memory.colour, "label": memory.label},
        "cpu": row.cpu_label,
    }


def _dashboard_job_row(card: JobCardView) -> dict[str, Any]:
    """One job of the Containers tab, as its table row."""
    containers = [_container_cell(card.agent_row, "smart_toy")] if card.agent_row else []
    containers += [_container_cell(row, "code") for row in card.executor_rows]
    return {
        "job_id": card.job_id,
        "title": card.title_label,
        "status": card.status,
        "spend": card.spend_label,
        "iteration": card.iteration,
        "owner": card.owner,
        "containers": containers,
    }


def _setup_dashboard_job_table(table: ui.table) -> None:
    table.add_slot("body-cell-job_id", render_job_id_slot())
    table.add_slot("body-cell-title", render_job_title_slot("title"))
    table.add_slot("body-cell-status", render_status_cell_slot())
    table.add_slot("body-cell-spend", _SPEND_SLOT)
    table.add_slot("body-cell-containers", _CONTAINER_LINES_SLOT)


def _setup_dashboard_orphan_table(table: ui.table) -> None:
    table.add_slot("body-cell-containers", _CONTAINER_LINES_SLOT)


class _ContainersDashboard:
    """The Containers tab showing one ``DashboardView`` at a time, each job a
    row of a paged table, redrawing only the parts a new view changes."""

    def __init__(self, view: DashboardView) -> None:
        self._view = view
        self._header = ui.column().classes("w-full")
        self._body = ui.column().classes("w-full")
        with self._body:
            self._jobs = PagedTable(
                self._job_page,
                columns=_DASHBOARD_JOB_COLUMNS,
                row_key="job_id",
                search_placeholder="Search jobs by ID, question or owner",
                empty="No job has a container.",
                error_message="Couldn't show the jobs. Check server logs.",
                marker="admin-container-jobs",
                setup=_setup_dashboard_job_table,
            )
            self._orphans = ui.expansion(
                icon="warning", value=app.storage.client.get(_ORPHANS_EXPANDED_KEY, False)
            ).classes("w-full mt-4 border border-orange-200 rounded")
            self._orphans.on_value_change(
                lambda event: app.storage.client.update({_ORPHANS_EXPANDED_KEY: event.value})
            )
            with self._orphans:
                self._orphan_table = PagedTable(
                    self._orphan_page,
                    columns=_DASHBOARD_ORPHAN_COLUMNS,
                    row_key="name",
                    search_placeholder="Search orphan containers by name",
                    empty="No orphan container.",
                    error_message="Couldn't show the orphan containers. Check server logs.",
                    marker="admin-orphan-containers",
                    setup=_setup_dashboard_orphan_table,
                    dense=True,
                )

    async def _job_page(self, search: str, offset: int, limit: int) -> TablePage:
        wanted = search.casefold()
        cards = [
            card
            for card in self._view.job_cards
            if not wanted
            or any(
                wanted in text.casefold() for text in (card.job_id, card.title_label, card.owner)
            )
        ]
        return TablePage(
            [_dashboard_job_row(card) for card in cards[offset : offset + limit]], len(cards)
        )

    async def _orphan_page(self, search: str, offset: int, limit: int) -> TablePage:
        wanted = search.casefold()
        rows = [row for row in self._view.orphan_rows if wanted in row.name.casefold()]
        return TablePage(
            [
                {"name": row.name, "containers": [_container_cell(row, "help_outline")]}
                for row in rows[offset : offset + limit]
            ],
            len(rows),
        )

    def _show_header(self) -> None:
        self._header.clear()
        with self._header:
            unavailable = _render_dashboard_unavailable_state(self._view)
            if not unavailable:
                _render_dashboard_totals(self._view.totals)
        self._body.set_visibility(not unavailable)

    def _show_orphan_count(self) -> None:
        self._orphans.set_text(f"Orphan Containers ({len(self._view.orphan_rows)})")
        self._orphans.set_visibility(bool(self._view.orphan_rows))

    async def show_first_pages(self) -> None:
        """Draw the whole tab for the view it was made with."""
        self._show_header()
        self._show_orphan_count()
        await self._jobs.show_first_page()
        await self._orphan_table.show_first_page()

    async def show(self, view: DashboardView) -> None:
        """Show ``view``, redrawing only the parts that differ from the last one."""
        previous, self._view = self._view, view
        if (previous.docker_available, previous.error_text, previous.totals) != (
            view.docker_available,
            view.error_text,
            view.totals,
        ):
            self._show_header()
        if previous.job_cards != view.job_cards:
            await self._jobs.reload()
        if previous.orphan_rows != view.orphan_rows:
            self._show_orphan_count()
            await self._orphan_table.reload()


def _render_dashboard_unavailable_state(view: DashboardView) -> bool:
    if not view.docker_available:
        render_alert_banner(
            title="Docker Unavailable",
            message=view.error_text or "Docker daemon is not reachable.",
            severity="warning",
        )
        return True
    if view.error_text:
        render_alert_banner(
            title="Dashboard Error",
            message=view.error_text,
            severity="error",
        )
        return True
    return False


def _render_dashboard_totals(totals: TotalsView) -> None:
    render_stat_badges(
        [
            ("Jobs", totals.jobs, "blue"),
            ("Agents", totals.agents, "green"),
            ("Executors", totals.executors, "orange"),
            ("Memory", totals.memory_label, ""),
            ("CPU", totals.cpu_label, ""),
        ],
        icon_map={
            "Jobs": "work",
            "Agents": "smart_toy",
            "Executors": "code",
            "Memory": "memory",
            "CPU": "speed",
        },
    )


def _group_title_label(title: str) -> str:
    """The job title as the panel shows it, truncated with an ellipsis."""
    return title[:60] + ("..." if len(title) > 60 else "")


def _total_memory_label(total_memory_mb: float) -> str:
    """The total memory figure as the summary row shows it."""
    return f"{total_memory_mb:.0f} MB"


def _total_cpu_label(total_cpu_percent: float) -> str:
    """The total CPU figure as the summary row shows it."""
    return f"{total_cpu_percent:.1f}%"


def _cpu_percent_label(cpu_percent: float) -> str:
    """The container CPU figure as the row shows it."""
    return f"CPU {cpu_percent:.1f}%"


def _memory_usage_label(memory_mb: float, memory_limit_mb: float) -> str:
    """The memory usage figure as the row shows it."""
    return f"{memory_mb:.0f}/{memory_limit_mb:.0f} MB"


def _memory_bar_fill(usage_percent: float) -> float:
    """The memory bar fill at the resolution the bar renders it."""
    return round(usage_percent, 3)


def _memory_bar_color(usage_percent: float) -> str:
    """The memory bar colour as the row shows it."""
    return "red" if usage_percent > 0.8 else "green"


@dataclass(frozen=True)
class MemoryUsageView:
    """The memory bar of a running container with a limit, at display granularity."""

    fill: float
    colour: str
    label: str


@dataclass(frozen=True)
class ContainerRowView:
    """One container row as the panel displays it, at display granularity."""

    name: str
    status: str
    uptime: str | None
    memory: MemoryUsageView | None
    cpu_label: str | None


@dataclass(frozen=True)
class JobCardView:
    """One job card as the panel displays it, at display granularity."""

    job_id: str
    title_label: str
    status: str
    iteration: str
    owner: str
    spend_label: str
    agent_row: ContainerRowView | None
    executor_rows: tuple[ContainerRowView, ...]


@dataclass(frozen=True)
class TotalsView:
    """The summary row as the panel displays it, at display granularity."""

    jobs: int
    agents: int
    executors: int
    memory_label: str
    cpu_label: str


@dataclass(frozen=True)
class DashboardView:
    """The whole containers panel as the panel displays it, at display granularity."""

    docker_available: bool
    error_text: str | None
    job_cards: tuple[JobCardView, ...]
    orphan_rows: tuple[ContainerRowView, ...]
    totals: TotalsView


def _container_row_view(ci: ContainerInfo) -> ContainerRowView:
    """The displayed values of one container row, formatted as the panel shows them."""
    if ci.status != "running":
        return ContainerRowView(
            name=ci.name, status=ci.status, uptime=None, memory=None, cpu_label=None
        )
    memory: MemoryUsageView | None = None
    if ci.memory_limit_mb > 0:
        usage_percent = ci.memory_mb / ci.memory_limit_mb
        memory = MemoryUsageView(
            fill=_memory_bar_fill(usage_percent),
            colour=_memory_bar_color(usage_percent),
            label=_memory_usage_label(ci.memory_mb, ci.memory_limit_mb),
        )
    return ContainerRowView(
        name=ci.name,
        status=ci.status,
        uptime=format_uptime(ci.uptime_seconds),
        memory=memory,
        cpu_label=_cpu_percent_label(ci.cpu_percent),
    )


def _job_card_view(group: JobContainerGroup) -> JobCardView:
    """The displayed values of one job card, formatted as the panel shows them."""
    return JobCardView(
        job_id=group.job_id,
        title_label=_group_title_label(group.title),
        status=group.status,
        iteration=f"Iteration {group.current_iteration}/{group.max_iterations}",
        owner=group.owner_email,
        spend_label=format_spend(group.spend_usd),
        agent_row=_container_row_view(group.agent_container) if group.agent_container else None,
        executor_rows=tuple(_container_row_view(ec) for ec in group.executor_containers),
    )


def _totals_view(totals: DashboardTotals) -> TotalsView:
    """The displayed values of the summary row, formatted as the panel shows them."""
    return TotalsView(
        jobs=totals.running_jobs,
        agents=totals.agent_containers,
        executors=totals.executor_containers,
        memory_label=_total_memory_label(totals.total_memory_mb),
        cpu_label=_total_cpu_label(totals.total_cpu_percent),
    )


def _dashboard_view(data: DashboardData) -> DashboardView:
    """The displayed values of the whole panel, formatted as the panel shows them."""
    error_text: str | None
    if not data.docker_available:
        error_text = data.error_message or "Docker daemon is not reachable."
    else:
        error_text = data.error_message
    return DashboardView(
        docker_available=data.docker_available,
        error_text=error_text,
        job_cards=tuple(_job_card_view(group) for group in data.job_groups),
        orphan_rows=tuple(_container_row_view(ci) for ci in data.orphan_containers),
        totals=_totals_view(data.totals),
    )


# =============================================================================
# Review Tokens Panel
# =============================================================================

_REVIEW_TOKEN_STATUS_SLOT = r"""
<q-td :props="props">
    <q-badge
        :color="{active: 'positive', redeemed: 'blue', expired: 'grey', revoked: 'negative'}[props.row.status] || 'grey'"
        :label="props.row.status"
    />
</q-td>
"""


def _review_token_columns() -> list[dict[str, Any]]:
    return [
        {
            "name": "label",
            "label": "Label",
            "field": "label",
            "align": "left",
            **shown_from("phone", wraps=True),
        },
        {"name": "status", "label": "Status", "field": "status", "align": "center"},
        {
            "name": "created_at",
            "label": "Created",
            "field": "created_at",
            "align": "left",
            **shown_from("tablet"),
        },
        {
            "name": "expires_at",
            "label": "Expires",
            "field": "expires_at",
            "align": "left",
            **shown_from("tablet"),
        },
    ]


def _review_tokens_query(search: str) -> Select[tuple[ReviewToken]]:
    """The review tokens whose label holds ``search``."""
    listed = select(ReviewToken)
    if search:
        listed = listed.where(contains(ReviewToken.label, search))
    return listed


def _review_token_rows(tokens: list[ReviewToken]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for token in tokens:
        rows.append(
            {
                "id": str(token.id),
                "label": token.label,
                "status": token.status,
                "created_at": token.created_at.strftime("%Y-%m-%d %H:%M")
                if token.created_at
                else "N/A",
                "expires_at": token.expires_at.strftime("%Y-%m-%d %H:%M")
                if token.expires_at
                else "Never",
                "can_revoke": token.is_active,
            }
        )
    return rows


async def _create_review_token(label: str, expiry_days: int) -> str | None:
    """Create a review token once the caller's admin session survives a re-check,
    returning its magic link, or None after telling the admin why not."""
    access = await admin_access()
    if access is None:
        return None
    current_user_id = get_current_user_id()
    if not current_user_id:
        ui.notify("You must be signed in", type="negative")
        return None

    expires_at = datetime.now(UTC) + timedelta(days=expiry_days)
    plaintext = generate_review_token()
    token_hash = _hash_token(plaintext)

    try:
        async with access.session() as session:
            review_token = ReviewToken(
                token_hash=token_hash,
                label=label,
                created_by_id=UUID(current_user_id),
                expires_at=expires_at,
            )
            session.add(review_token)
            await session.commit()
    except Exception as exc:
        logger.error("Failed to create review token: %s", exc, exc_info=True)
        ui.notify("Failed to create token. Please try again.", type="negative")
        return None

    settings = get_settings()
    return f"{settings.auth.app_url}/review/{plaintext}"


def _create_token_dialog(on_created: Callable[[], Awaitable[None]]) -> ui.dialog:
    """The closed dialog labelling and creating a review token."""
    with ui.dialog() as dialog, ui.card().classes("w-96"):
        render_dialog_title(dialog, "Create Review Token").classes("text-lg font-bold")
        label_input = (
            ui.input(
                label="Reviewer Label",
                placeholder="e.g., Reviewer 1, Nature Review Panel",
                validation={
                    "Required": lambda v: bool(v and v.strip()),
                    "Max 200 chars": lambda v: len(v) <= 200 if v else True,
                },
            )
            .props("outlined dense autofocus")
            .classes("w-full")
        )
        expiry_input = (
            ui.number(label="Expiry (days)", value=30, min=1, max=365)
            .props("outlined dense")
            .classes("w-full")
        )

        @in_page_client
        async def create_token() -> None:
            if not create_button.enabled:
                return
            create_button.disable()
            try:
                label = (label_input.value or "").strip()
                if not label:
                    label_input.validate()
                    ui.notify("Reviewer label is required", type="negative")
                    return
                magic_link = await _create_review_token(label, int(expiry_input.value or 30))
                if magic_link is None:
                    return
                dialog.close()
                await _show_token_created_dialog(magic_link)
                await on_created()
            finally:
                create_button.enable()

        create_button = render_dialog_actions(
            on_confirm=create_token, on_cancel=dialog.close, confirm_label="Create"
        )
    empty_on_open(dialog, label_input)
    return dialog


async def render_review_tokens_panel() -> None:
    """Render the review tokens management panel."""
    with ui.column().classes("w-full gap-4"):
        ui.markdown(
            "Generate magic links for anonymous reviewers. "
            "Each token creates an anonymous account on first use."
        )

        create_dialog = _create_token_dialog(lambda: tokens.show_first_page())
        with render_search_actions() as actions:
            revoke_button = TickedAction(
                "revoke-tokens",
                "block",
                "negative",
                "Revoke the ticked tokens",
                lambda ticked: _open_revoke_tokens_dialog(ticked, revoked),
                applies=lambda row: bool(row["can_revoke"]),
            )
            render_search_action(
                "open-create-token", "add", "primary", "Create a review token", create_dialog.open
            )

        async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
            access = await admin_access()
            if access is None:
                return None
            listed = _review_tokens_query(search)
            async with access.session() as session:
                total = await count_rows(session, listed)
                page = await session.execute(
                    listed.order_by(ReviewToken.created_at.desc(), ReviewToken.id)
                    .offset(offset)
                    .limit(limit)
                )
                return TablePage(_review_token_rows(list(page.scalars())), total)

        async def revoked() -> None:
            tokens.clear_selection()
            await tokens.reload()

        def setup(table: ui.table) -> None:
            table.add_slot("body-cell-status", _REVIEW_TOKEN_STATUS_SLOT)

        tokens = PagedTable(
            load_page,
            columns=_review_token_columns(),
            row_key="id",
            search_placeholder="Search review tokens by label",
            empty="No review tokens yet. Create one to get started.",
            error_message="Failed to load review tokens. Check server logs.",
            marker="review-tokens",
            setup=setup,
            dense=True,
            selection="multiple",
            ticked_actions=[revoke_button],
            beside_search=actions,
        )
    await tokens.reload()


async def _show_token_created_dialog(magic_link: str) -> None:
    """Show one-time dialog with the magic link (shown only once)."""
    with ui.dialog().props("persistent") as dialog, ui.card().classes("w-full max-w-lg"):
        render_dialog_title(dialog, "Review Token Created").classes("text-lg font-bold mb-2")
        with ui.row().classes("w-full bg-amber-100 border-l-4 border-amber-500 p-3 mb-4"):
            ui.icon("warning", color="amber-700").classes("mr-2")
            ui.label("Copy this link now. You won't be able to see it again!").classes(
                "text-amber-800"
            )
        with ui.row().classes("w-full gap-2 items-center"):
            link_display = ui.input(value=magic_link).classes("flex-grow")
            link_display.props("readonly outlined dense")

            async def copy_link() -> None:
                await ui.run_javascript(f"navigator.clipboard.writeText({magic_link!r})")
                ui.notify("Link copied to clipboard", type="positive")

            name_icon_button(
                ui.button(icon="content_copy", on_click=copy_link).props("flat color=primary"),
                "Copy to clipboard",
            )
        ui.markdown("Send this link to the reviewer. It opens a sign-in page for them.").classes(
            "mt-4 text-sm text-gray-600"
        )
        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("Done", on_click=dialog.close).props("color=primary")
    dialog.open()


@in_page_client
async def _revoke_review_tokens(
    labels: dict[UUID, str], on_revoked: Callable[[], Awaitable[None]]
) -> None:
    """Revoke the tokens in ``labels``, their labels by id, once the caller's
    admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return

    async def revoke(token_id: UUID) -> bool:
        async with access.session() as session:
            revoked, _ = await revoke_review_token(session, token_id)
        return revoked

    await change_each(
        labels,
        revoke,
        done=lambda count: f"Revoked {counted(count, 'review token')}",
        undone="Could not revoke",
    )
    await on_revoked()


async def _open_revoke_tokens_dialog(
    token_ids: list[str], on_revoked: Callable[[], Awaitable[None]]
) -> None:
    """Ask before revoking the tokens among ``token_ids`` that are still active."""
    access = await admin_access()
    if access is None:
        return
    async with access.session() as session:
        found = await session.scalars(
            _review_tokens_query("")
            .where(ReviewToken.is_active, ReviewToken.id.cast(String).in_(token_ids))
            .order_by(ReviewToken.created_at.desc(), ReviewToken.id)
        )
        labels = {token.id: token.label for token in found}
    if not labels:
        await on_revoked()
        return
    one = len(labels) == 1
    count = counted(len(labels), "review token")
    open_confirm_dialog(
        title="Revoke review token" if one else "Revoke review tokens",
        question="Revoke this review token?" if one else f"Revoke these {count}?",
        items=list(labels.values()),
        detail="The link stops working and the reviewer's open sessions end."
        if one
        else "Their links stop working and the reviewers' open sessions end.",
        confirm_label=f"Revoke {count}",
        run=partial(_revoke_review_tokens, labels, on_revoked),
    )
