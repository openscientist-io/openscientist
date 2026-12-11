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
from nicegui.events import GenericEventArguments
from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.administrators import grant_admin, revoke_admin
from openscientist.admin.approvals import (
    APPROVAL_WINDOW,
    PendingAccount,
    PendingSummary,
    approve_users,
    describe_wait,
    email_domain,
    pending_accounts,
    pending_summary,
    remove_approval,
)
from openscientist.admin.orphan_jobs import (
    assign_orphaned_job,
    count_orphaned_jobs,
    list_orphaned_jobs,
)
from openscientist.auth.fastapi_routes import _hash_token, generate_review_token
from openscientist.auth.middleware import get_current_user_id, require_admin, require_auth
from openscientist.budget import format_spend
from openscientist.database.models import Administrator, Job, ReviewToken, Session, User
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.job.types import JobStatus
from openscientist.settings import get_settings
from openscientist.webapp_components.components.badges import render_job_id_badge
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    FONTAWESOME_HEAD_HTML,
    STATUS_COLORS,
    format_uptime,
    make_action_button_slot,
    render_container_status_badge,
    render_dialog_actions,
    render_empty_state,
    render_field_row,
    render_stat_badges,
    render_user_search,
)
from openscientist.webapp_components.components.job_table import render_job_id_slot
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.paged_table import PagedTable, TablePage
from openscientist.webapp_components.pages.billing import render_billing_panel
from openscientist.webapp_components.pages.feedback_panel import render_feedback_panel
from openscientist.webapp_components.pages.settings_panel import render_settings_panel
from openscientist.webapp_components.pages.usage_panel import render_usage_panel
from openscientist.webapp_components.utils import in_page_client, session_checked_timer
from openscientist.webapp_components.utils.permissions import admin_access, admin_user_id

if TYPE_CHECKING:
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
    # Before the page is sent, so the links go into the first HTML the
    # browser receives and the settings icons render without a flash.
    ui.add_head_html(FONTAWESOME_HEAD_HTML)
    page_user_id = get_current_user_id()
    assert page_user_id is not None
    render_navigator(active_page="admin")

    with ui.column().classes("w-full max-w-6xl mx-auto p-4 gap-6"):
        ui.markdown("# Admin")

        # Tabs for different admin functions
        with ui.tabs().classes("w-full") as tabs:
            orphaned_tab = ui.tab("Orphaned Jobs", icon="work_off")
            users_tab = ui.tab("Users", icon="people")
            pending_tab = ui.tab("Pending Approval", icon="how_to_reg")
            with pending_tab:
                pending_badge = ui.badge(color="orange").props("floating")
                pending_badge.set_visibility(False)
            feedback_tab = ui.tab("Feedback", icon="feedback")
            with feedback_tab:
                unread_badge = ui.badge(color="red").props("floating")
                unread_badge.set_visibility(False)
            review_tokens_tab = ui.tab("Review Tokens", icon="rate_review")
            containers_tab = ui.tab("Containers", icon="dns")
            billing_tab = ui.tab("Billing", icon="payments")
            usage_tab = ui.tab("Usage", icon="insights")
            settings_tab = ui.tab("Settings", icon="tune")

        with ui.tab_panels(tabs, value=users_tab).classes("w-full"):
            # Orphaned Jobs Panel (deferred, filled below)
            orphaned_panel = ui.tab_panel(orphaned_tab)

            def show_pending_count(count: int) -> None:
                pending_badge.set_text(str(count))
                pending_badge.set_visibility(count > 0)

            # Before any ui.timer, which would make NiceGUI send the page early.
            approval_tables = ApprovalTables(show_pending_count)
            with ui.tab_panel(users_tab):
                await render_users_panel(approval_tables)
            with ui.tab_panel(pending_tab):
                await render_pending_panel(approval_tables)

            with orphaned_panel:
                ui.timer(0.1, render_orphaned_jobs_panel, once=True)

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
    {"name": "id", "label": "Job ID", "field": "id", "align": "left"},
    {"name": "title", "label": "Title", "field": "title", "align": "left"},
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {"name": "created_at", "label": "Created", "field": "created_at", "align": "left"},
    {"name": "actions", "label": "Actions", "field": "actions", "align": "center"},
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
    table.add_slot(
        "body-cell-actions",
        make_action_button_slot(label="Assign", event_name="assign", icon="person_add"),
    )
    table.on("view-job", lambda e: ui.navigate.to(f"/job/{e.args}"))

    async def handle_assign(e: Any) -> None:
        await show_assign_dialog(e.args["full_id"])

    table.on("assign", handle_assign)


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

    return PagedTable(
        load_page,
        columns=_ORPHANED_JOB_COLUMNS,
        row_key="full_id",
        search_placeholder="Search orphaned jobs by ID or question",
        empty_message="No orphaned jobs found.",
        error_message="Error loading jobs. Check server logs for details.",
        setup=_setup_orphaned_jobs_table,
    )


async def render_orphaned_jobs_panel() -> None:
    """Render the orphaned jobs management panel."""
    await orphaned_jobs_table().reload()


async def show_assign_dialog(job_id: str) -> None:
    """Show dialog to assign a job to a user."""
    selected_user: dict[str, Any] | None = None

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        ui.label("Assign Job to User").classes("text-lg font-bold mb-4")
        with ui.row().classes("items-center gap-2 mb-4"):
            ui.label("Job:").classes("text-sm text-gray-600")
            render_job_id_badge(job_id)

        # User search using shared component
        async def on_user_select(user_data: dict[str, Any]) -> None:
            nonlocal selected_user
            selected_user = user_data
            search_input.value = f"{user_data['name']} ({user_data['email']})"
            results_container.clear()

        search_input, results_container = await render_user_search(
            on_select=on_user_select,
            placeholder="Search users by email or name",
        )

        # Action handlers
        async def do_assign() -> None:
            if not selected_user:
                ui.notify("Please select a user", color="negative")
                return
            try:
                user_id = str(selected_user["id"])
            except KeyError:
                ui.notify("Invalid user selection", color="negative")
                return
            await _confirm_assign_orphaned_job(job_id, user_id, dialog=dialog)

        render_dialog_actions(
            on_confirm=do_assign,
            on_cancel=dialog.close,
            confirm_label="Assign",
        )

    dialog.open()


async def _confirm_assign_orphaned_job(
    job_id: str, selected_user_id: str, *, dialog: ui.dialog
) -> None:
    """Assign an orphaned job once the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return
    try:
        job_uuid, user_uuid = UUID(job_id), UUID(selected_user_id)
        async with access.session() as session:
            result = await assign_orphaned_job(session=session, job_id=job_uuid, user_id=user_uuid)
        if result.ok:
            ui.notify("Job assigned successfully", color="positive")
            dialog.close()
            ui.navigate.reload()
            return
        if result.reason == "job_not_found":
            ui.notify("Job not found", color="negative")
            return
        if result.reason == "already_owned":
            ui.notify("Job is no longer orphaned", color="warning")
            return
        if result.reason == "user_not_found":
            ui.notify("Selected user was not found", color="negative")
            return
        ui.notify("Failed to assign job", color="negative")
    except (TypeError, KeyError, ValueError):
        ui.notify("Invalid user selection", color="negative")
    except Exception as e:
        logger.error("Error assigning job: %s", e, exc_info=True)
        ui.notify("Failed to assign job. Check server logs.", color="negative")


async def delete_user(session: AsyncSession, user_id: UUID) -> tuple[bool, str]:
    """
    Delete a user from the system.

    Args:
        session: Admin database session
        user_id: User to delete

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

    stmt = select(User).where(User.id == user_id)
    result = await session.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        return False, "User not found"

    await session.execute(
        update(User)
        .where(
            User.id.in_(
                select(ReviewToken.redeemed_by_id).where(ReviewToken.created_by_id == user_id)
            )
        )
        .values(is_active=False)
    )
    await session.execute(
        update(ReviewToken).where(ReviewToken.redeemed_by_id == user_id).values(is_active=False)
    )
    await session.delete(user)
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


def _admin_users_columns() -> list[dict[str, str]]:
    return [
        {"name": "name", "label": "Name", "field": "name", "align": "left"},
        {"name": "email", "label": "Email", "field": "email", "align": "left"},
        {"name": "created_at", "label": "Joined", "field": "created_at", "align": "left"},
        {"name": "job_count", "label": "Jobs", "field": "job_count", "align": "center"},
        {
            "name": "approval_status",
            "label": "Approval",
            "field": "approval_status",
            "align": "center",
        },
        {
            "name": "priority_status",
            "label": "Priority",
            "field": "priority_status",
            "align": "center",
        },
        {"name": "admin_status", "label": "Admin", "field": "admin_status", "align": "center"},
        {"name": "actions", "label": "Actions", "field": "actions", "align": "center"},
    ]


async def _build_admin_user_rows(session: Any, users: list[User]) -> list[dict[str, object]]:
    # Single aggregated query instead of N+1 per-user queries
    user_ids = [u.id for u in users]
    stmt = (
        select(Job.owner_id, func.count(Job.id))
        .where(Job.owner_id.in_(user_ids))
        .group_by(Job.owner_id)
    )
    result = await session.execute(stmt)
    job_counts: dict[Any, int] = dict(result.all())
    admins = set(
        (
            await session.execute(
                select(Administrator.user_id).where(Administrator.user_id.in_(user_ids))
            )
        ).scalars()
    )

    return [
        {
            "id": str(user.id),
            "name": user.name or "N/A",
            "email": user.email,
            "created_at": user.created_at.strftime("%Y-%m-%d") if user.created_at else "N/A",
            "job_count": job_counts.get(user.id, 0),
            "approval_status": "Approved" if user.is_approved else "Pending",
            "is_approved": bool(user.is_approved),
            "priority_status": "Priority" if user.is_priority else "Normal",
            "is_priority": bool(user.is_priority),
            "admin_status": "Admin" if user.id in admins else "User",
            "is_admin": user.id in admins,
        }
        for user in users
    ]


async def _approve_accounts(
    user_ids: list[UUID], on_changed: Callable[[], Awaitable[None]]
) -> None:
    """Approve ``user_ids`` on the caller's own session, which Postgres checks."""
    actor_id = await admin_user_id()
    if actor_id is None:
        return
    try:
        success, message = await approve_users(actor_id, user_ids)
    except Exception as ex:
        logger.error("Error approving users %s: %s", user_ids, ex, exc_info=True)
        ui.notify("Failed to approve. Check server logs.", color="negative")
        return
    ui.notify(message, color="positive" if success else "info")
    if success:
        await on_changed()


async def _handle_approval_update(
    e: Any, is_approved: bool, reload_users: Callable[[], Awaitable[None]]
) -> None:
    try:
        target = UUID(e.args.get("id"))
    except (TypeError, ValueError):
        ui.notify("Invalid user selection", color="negative")
        return
    if is_approved:
        await _approve_accounts([target], reload_users)
        return
    actor_id = await admin_user_id()
    if actor_id is None:
        return
    try:
        success, message = await remove_approval(actor_id, target)
    except Exception as ex:
        logger.error("Error removing the approval of user %s: %s", target, ex, exc_info=True)
        ui.notify("Failed to remove user approval. Check server logs.", color="negative")
        return
    ui.notify(message, color="positive" if success else "info")
    if success:
        await reload_users()


async def _handle_priority_update(
    e: Any, is_priority: bool, reload_users: Callable[[], Awaitable[None]]
) -> None:
    access = await admin_access()
    if access is None:
        return
    user_id = e.args.get("id")
    if not user_id:
        ui.notify("Invalid user selection", color="negative")
        return
    try:
        target = UUID(user_id)
        async with access.session() as session:
            success, message = await set_user_priority_status(
                session, target, is_priority=is_priority
            )
    except ValueError:
        ui.notify("Invalid user selection", color="negative")
        return
    except Exception as ex:
        logger.error("Error setting priority of user %s: %s", user_id, ex, exc_info=True)
        ui.notify("Failed to change the user's priority. Check server logs.", color="negative")
        return
    ui.notify(message, color="positive" if success else "info")
    if success:
        await reload_users()


def _setup_admin_users_table(
    users_table: ui.table, reload_users: Callable[[], Awaitable[None]]
) -> None:
    users_table.add_slot(
        "body-cell-approval_status",
        """
        <q-td :props="props">
            <q-badge
                :color="props.row.is_approved ? 'positive' : 'warning'"
                :label="props.row.approval_status"
            />
        </q-td>
        """,
    )
    users_table.add_slot(
        "body-cell-priority_status",
        """
        <q-td :props="props">
            <q-badge
                :color="props.row.is_priority ? 'purple' : 'grey'"
                :label="props.row.priority_status"
            />
        </q-td>
        """,
    )
    users_table.add_slot(
        "body-cell-admin_status",
        """
        <q-td :props="props">
            <q-badge
                :color="props.row.is_admin ? 'primary' : 'grey'"
                :label="props.row.admin_status"
            />
        </q-td>
        """,
    )
    users_table.add_slot(
        "body-cell-actions",
        """
        <q-td :props="props">
            <div class="row items-center gap-1 justify-center flex-wrap">
                <q-btn
                    v-if="!props.row.is_approved"
                    flat
                    dense
                    size="sm"
                    color="positive"
                    icon="check"
                    @click="$parent.$emit('approve-user', props.row)"
                >
                    <q-tooltip>Approve user</q-tooltip>
                </q-btn>
                <q-btn
                    v-else
                    flat
                    dense
                    size="sm"
                    color="warning"
                    icon="remove_circle"
                    @click="$parent.$emit('unapprove-user', props.row)"
                >
                    <q-tooltip>Remove approval</q-tooltip>
                </q-btn>
                <q-btn
                    v-if="!props.row.is_priority"
                    flat
                    dense
                    size="sm"
                    color="purple"
                    icon="bolt"
                    @click="$parent.$emit('prioritise-user', props.row)"
                >
                    <q-tooltip>Make priority user</q-tooltip>
                </q-btn>
                <q-btn
                    v-else
                    flat
                    dense
                    size="sm"
                    color="grey"
                    icon="bolt"
                    @click="$parent.$emit('deprioritise-user', props.row)"
                >
                    <q-tooltip>Remove priority</q-tooltip>
                </q-btn>
                <q-btn
                    v-if="!props.row.is_admin"
                    flat
                    dense
                    size="sm"
                    color="primary"
                    icon="admin_panel_settings"
                    @click="$parent.$emit('grant-admin', props.row)"
                >
                    <q-tooltip>Make admin</q-tooltip>
                </q-btn>
                <q-btn
                    v-else
                    flat
                    dense
                    size="sm"
                    color="grey"
                    icon="remove_moderator"
                    @click="$parent.$emit('revoke-admin', props.row)"
                >
                    <q-tooltip>Remove admin</q-tooltip>
                </q-btn>
                <q-btn
                    flat
                    dense
                    size="sm"
                    color="negative"
                    icon="delete"
                    @click="$parent.$emit('delete-user', props.row)"
                >
                    <q-tooltip>Delete user</q-tooltip>
                </q-btn>
            </div>
        </q-td>
        """,
    )

    async def approve_user(e: Any) -> None:
        await _handle_approval_update(e, is_approved=True, reload_users=reload_users)

    async def unapprove_user(e: Any) -> None:
        await _handle_approval_update(e, is_approved=False, reload_users=reload_users)

    async def prioritise_user(e: Any) -> None:
        await _handle_priority_update(e, is_priority=True, reload_users=reload_users)

    async def deprioritise_user(e: Any) -> None:
        await _handle_priority_update(e, is_priority=False, reload_users=reload_users)

    async def handle_delete_user(e: Any) -> None:
        user_id = e.args.get("id")
        user_name = e.args.get("name", "this user")
        if not user_id:
            ui.notify("Invalid user selection", color="negative")
            return
        _open_delete_user_dialog(
            user_id=user_id,
            user_name=user_name,
            on_deleted=reload_users,
        )

    def open_admin_rights_dialog(e: Any, grant: bool) -> None:
        try:
            user_id = UUID(e.args.get("id"))
        except (TypeError, ValueError):
            ui.notify("Invalid user selection", color="negative")
            return
        _open_admin_rights_dialog(
            user_id=user_id,
            user_name=e.args.get("name", "this user"),
            grant=grant,
            on_changed=reload_users,
        )

    users_table.on("approve-user", approve_user)
    users_table.on("unapprove-user", unapprove_user)
    users_table.on("prioritise-user", prioritise_user)
    users_table.on("deprioritise-user", deprioritise_user)
    users_table.on("delete-user", handle_delete_user)
    users_table.on("grant-admin", partial(open_admin_rights_dialog, grant=True))
    users_table.on("revoke-admin", partial(open_admin_rights_dialog, grant=False))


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
            ui.label("Make Admin").classes("text-lg font-bold mb-2")
            ui.label(f'Make "{user_name}" an admin?').classes("mb-2")
            ui.label(
                "Admins get this whole Admin page, including users, settings and other admins."
            ).classes("text-sm text-gray-600 mb-4")
        else:
            ui.label("Remove Admin").classes("text-lg font-bold mb-2")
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
    ui.notify(message, color="positive" if success else "negative")
    dialog.close()
    if success:
        await on_changed()


def _open_delete_user_dialog(
    *,
    user_id: str,
    user_name: str,
    on_deleted: Callable[[], Awaitable[None]],
) -> None:
    """Open confirmation dialog for user deletion."""

    async def do_delete() -> None:
        await _confirm_delete_user(user_id, dialog=dialog, on_deleted=on_deleted)

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        ui.label("Delete User").classes("text-lg font-bold mb-2")
        ui.label(f'Are you sure you want to delete "{user_name}"?').classes("mb-2")
        ui.label("This will remove the user account. Their jobs will become orphaned.").classes(
            "text-sm text-gray-600 mb-4"
        )
        render_dialog_actions(
            on_confirm=do_delete,
            on_cancel=dialog.close,
            confirm_label="Delete",
            confirm_props="color=negative",
        )
    dialog.open()


@in_page_client
async def _confirm_delete_user(
    user_id: str,
    *,
    dialog: ui.dialog,
    on_deleted: Callable[[], Awaitable[None]],
) -> None:
    """Delete a user once the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return
    try:
        target = UUID(user_id)
        async with access.session() as session:
            success, message = await delete_user(session, target)
        ui.notify(message, color="positive" if success else "negative")
        dialog.close()
        if success:
            await on_deleted()
    except ValueError:
        ui.notify("Invalid user selection", color="negative")
    except Exception as ex:
        logger.error("Error deleting user %s: %s", user_id, ex, exc_info=True)
        ui.notify("Failed to delete user. Check server logs.", color="negative")


def _admin_users_query(current_user_id: str | None, search: str) -> Select[tuple[User]]:
    """The users whose name or email holds ``search``, without the admin viewing them."""
    listed = select(User)
    if current_user_id:
        listed = listed.where(User.id != UUID(current_user_id))
    if search:
        listed = listed.where(contains(User.name, search) | contains(User.email, search))
    return listed


async def _admin_user_page(
    session: AsyncSession,
    current_user_id: str | None,
    *,
    search: str,
    offset: int,
    limit: int,
) -> TablePage:
    """One page of the users table, newest first, without the admin viewing it."""
    listed = _admin_users_query(current_user_id, search)
    total = await count_rows(session, listed)
    page = await session.execute(
        listed.order_by(User.created_at.desc(), User.id).offset(offset).limit(limit)
    )
    return TablePage(await _build_admin_user_rows(session, list(page.scalars())), total)


class ApprovalTables:
    """The admin tables showing whether accounts are approved, reloaded
    together after any change to a user, with the pending count shown by
    ``show_pending_count``."""

    def __init__(self, show_pending_count: Callable[[int], None] | None = None) -> None:
        self.show_pending_count = show_pending_count or (lambda _count: None)
        self._tables: list[PagedTable] = []

    def add(self, table: PagedTable) -> None:
        """Reload ``table`` after every change."""
        self._tables.append(table)

    async def changed(self) -> None:
        """Show every table again after a user changed."""
        for table in self._tables:
            await table.reload()


async def render_users_panel(tables: ApprovalTables | None = None) -> None:
    """Render the users management panel."""
    current_user_id = _get_admin_current_user_id()
    approval_tables = tables or ApprovalTables()

    async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
        access = await admin_access()
        if access is None:
            return None
        async with access.session() as session:
            return await _admin_user_page(
                session, current_user_id, search=search, offset=offset, limit=limit
            )

    with ui.column().classes("w-full gap-4"):
        ui.markdown("## All Users")
        ui.markdown("View all registered users in the system.")
        users = PagedTable(
            load_page,
            columns=_admin_users_columns(),
            row_key="id",
            search_placeholder="Search users by name or email",
            empty_message="No other users found." if current_user_id else "No users found.",
            error_message="Error loading users. Check server logs for details.",
            setup=lambda table: _setup_admin_users_table(table, approval_tables.changed),
        )
    approval_tables.add(users)
    await users.reload()


_PENDING_COLUMNS = [
    {"name": "name", "label": "Name", "field": "name", "align": "left"},
    {"name": "email", "label": "Email", "field": "email", "align": "left"},
    {"name": "domain", "label": "Email domain", "field": "domain", "align": "left"},
    {"name": "providers", "label": "Signs in with", "field": "providers", "align": "left"},
    {"name": "signed_up", "label": "Signed up", "field": "signed_up", "align": "left"},
    {"name": "waiting", "label": "Waiting", "field": "waiting", "align": "left"},
    {"name": "actions", "label": "Actions", "field": "actions", "align": "center"},
]


def _pending_rows(accounts: list[PendingAccount], now: datetime) -> list[dict[str, object]]:
    return [
        {
            "id": str(account.id),
            "name": account.name or "N/A",
            "email": account.email,
            "domain": email_domain(account.email),
            "providers": ", ".join(account.providers) or "None",
            "signed_up": account.signed_up_at.strftime("%Y-%m-%d %H:%M"),
            "waiting": describe_wait(now - account.signed_up_at),
        }
        for account in accounts
    ]


def pending_summary_text(summary: PendingSummary, now: datetime) -> str:
    """The pending accounts and the recent approval wait, in sentences."""
    if summary.count == 0 or summary.oldest_signed_up_at is None:
        waiting = "No account is waiting for approval."
    else:
        accounts = "1 account is" if summary.count == 1 else f"{summary.count} accounts are"
        longest = describe_wait(now - summary.oldest_signed_up_at)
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


async def render_pending_panel(tables: ApprovalTables | None = None) -> None:
    """Render the accounts waiting for approval, the longest waiting first,
    with approval of the ticked ones."""
    approval_tables = tables or ApprovalTables()

    async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
        access = await admin_access()
        if access is None:
            return None
        now = datetime.now(UTC)
        async with access.session() as session:
            accounts, total = await pending_accounts(
                session, search=search, offset=offset, limit=limit
            )
            summary = await pending_summary(session, now)
        summary_label.set_text(pending_summary_text(summary, now))
        approve_button.set_visibility(summary.count > 0)
        approval_tables.show_pending_count(summary.count)
        return TablePage(_pending_rows(accounts, now), total)

    async def approve_ticked() -> None:
        ticked = [UUID(str(row["id"])) for row in pending.selected]
        if not ticked:
            ui.notify("Tick the accounts to approve first.", type="info")
            return
        await _approve_accounts(ticked, approve_done)

    async def approve_done() -> None:
        pending.clear_selection()
        approve_button.set_text("Approve ticked")
        await approval_tables.changed()

    def setup(table: ui.table) -> None:
        table.add_slot(
            "body-cell-actions",
            make_action_button_slot(
                label="Approve", event_name="approve-user", icon="check", color="positive"
            ),
        )

        async def approve_row(event: GenericEventArguments) -> None:
            await _handle_approval_update(event, is_approved=True, reload_users=approve_done)

        table.on("approve-user", approve_row)
        table.on_select(
            lambda event: approve_button.set_text(
                f"Approve ticked ({len(event.selection)})" if event.selection else "Approve ticked"
            )
        )

    with ui.column().classes("w-full gap-4"):
        ui.markdown("## Pending Approval")
        summary_label = ui.label().classes("text-sm text-gray-700")
        approve_button = ui.button(
            "Approve ticked", icon="done_all", on_click=approve_ticked
        ).props("color=positive")
        pending = PagedTable(
            load_page,
            columns=_PENDING_COLUMNS,
            row_key="id",
            search_placeholder="Search pending accounts by name, email or domain",
            empty_message="No account is waiting for approval.",
            error_message="Error loading pending accounts. Check server logs for details.",
            setup=setup,
            selection="multiple",
        )
    approval_tables.add(pending)
    await pending.reload()


async def render_containers_panel(page_user_id: str) -> None:
    """Render the real-time container dashboard panel. Every tick rechecks the
    caller's admin rights, and the first tick without them stops the timer."""
    from openscientist.webapp_components.utils.container_dashboard import (
        collect_dashboard_data,
    )

    @ui.refreshable
    def render_dashboard(view: DashboardView) -> None:
        _render_dashboard_content(view)

    access = await admin_access()
    if access is None:
        return
    view = _dashboard_view(await collect_dashboard_data(access))
    render_dashboard(view)

    async def guarded_refresh() -> None:
        nonlocal view
        tick_access = await admin_access()
        if tick_access is None:
            timer.deactivate()
            return
        new_view = _dashboard_view(await collect_dashboard_data(tick_access))
        if new_view == view:
            return
        view = new_view
        render_dashboard.refresh(new_view)

    timer = session_checked_timer(3.0, guarded_refresh, page_user_id)


def _job_status_color(status: str) -> str:
    """The badge colour every other page uses for ``status``."""
    try:
        return STATUS_COLORS[JobStatus(status)]
    except ValueError:
        return "gray"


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


def _render_dashboard_job_groups(view: DashboardView) -> None:
    for card in view.job_cards:
        with ui.card().classes("w-full mb-3"):
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                render_job_id_badge(card.job_id)
                ui.label(card.title_label).classes("font-medium text-sm flex-grow")
                ui.badge(card.status, color=_job_status_color(card.status)).classes("px-2")
                ui.badge(card.spend_label, color="green").props("text-color=white").classes(
                    "px-1.5 py-0.5"
                )
                ui.label(card.iteration).classes("text-xs text-gray-500")
                ui.label(card.owner).classes("text-xs text-gray-400")

            ui.separator()

            if card.agent_row:
                _render_container_row(card.agent_row, icon="smart_toy")
            for row in card.executor_rows:
                _render_container_row(row, icon="code")

            if card.agent_row is None and not card.executor_rows:
                ui.label("No containers").classes("text-gray-400 text-sm px-2 py-1")


def _render_dashboard_orphan_containers(view: DashboardView) -> None:
    if not view.orphan_rows:
        return
    key = "admin_orphan_containers_expanded"
    expanded = app.storage.client.get(key, False)
    exp = ui.expansion(
        f"Orphan Containers ({len(view.orphan_rows)})",
        icon="warning",
        value=expanded,
    ).classes("w-full mt-4 border border-orange-200 rounded")
    exp.on_value_change(lambda e: app.storage.client.update({key: e.value}))
    with exp:
        for row in view.orphan_rows:
            _render_container_row(row, icon="help_outline")


def _render_dashboard_content(view: DashboardView) -> None:
    if _render_dashboard_unavailable_state(view):
        return
    _render_dashboard_totals(view.totals)
    if not view.job_cards and not view.orphan_rows:
        render_empty_state("No OpenScientist containers are currently running.")
        return
    _render_dashboard_job_groups(view)
    _render_dashboard_orphan_containers(view)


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


def _render_container_row(row: ContainerRowView, icon: str = "dns") -> None:
    """Render a single container as a compact row."""
    with ui.row().classes("w-full items-center gap-3 px-2 py-1"):
        ui.icon(icon, size="sm").classes("text-gray-500")
        ui.label(row.name).classes("text-xs font-mono text-gray-700").style("min-width: 180px")
        render_container_status_badge(row.status)

        if row.uptime is not None:
            ui.label(row.uptime).classes("text-xs text-gray-500")

            if row.memory is not None:
                with ui.column().classes("gap-0").style("min-width: 100px"):
                    ui.linear_progress(value=row.memory.fill, size="8px").props(
                        f"color={row.memory.colour}"
                    )
                    ui.label(row.memory.label).classes("text-xs text-gray-400")

            if row.cpu_label is not None:
                ui.label(row.cpu_label).classes("text-xs text-gray-500")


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

_REVIEW_TOKEN_ACTIONS_SLOT = r"""
<q-td :props="props">
    <q-btn
        v-if="props.row.can_revoke"
        flat
        dense
        size="sm"
        color="negative"
        icon="block"
        @click="$parent.$emit('revoke', props.row)"
    >
        <q-tooltip>Revoke token</q-tooltip>
    </q-btn>
    <span v-else class="text-grey">-</span>
</q-td>
"""


def _review_token_columns() -> list[dict[str, Any]]:
    return [
        {"name": "label", "label": "Label", "field": "label", "align": "left"},
        {"name": "status", "label": "Status", "field": "status", "align": "center"},
        {"name": "created_at", "label": "Created", "field": "created_at", "align": "left"},
        {"name": "expires_at", "label": "Expires", "field": "expires_at", "align": "left"},
        {"name": "actions", "label": "Actions", "field": "actions", "align": "center"},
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


async def _create_review_token(label: str, expiry_days: int) -> None:
    """Create a review token once the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return
    current_user_id = get_current_user_id()
    if not current_user_id:
        ui.notify("You must be signed in", type="negative")
        return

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
        return

    settings = get_settings()
    magic_link = f"{settings.auth.app_url}/review/{plaintext}"
    await _show_token_created_dialog(magic_link)


async def render_review_tokens_panel() -> None:
    """Render the review tokens management panel."""
    with ui.column().classes("w-full gap-4"):
        ui.markdown("## Review Tokens")
        ui.markdown(
            "Generate magic links for anonymous reviewers. "
            "Each token creates an anonymous account on first use."
        )

        # Create section
        with ui.card().classes("w-full"):
            ui.label("Create Review Token").classes("text-lg font-bold mb-2")
            with render_field_row():
                label_input = ui.input(
                    label="Reviewer Label",
                    placeholder="e.g., Reviewer 1, Nature Review Panel",
                    validation={
                        "Required": lambda v: bool(v and v.strip()),
                        "Max 200 chars": lambda v: len(v) <= 200 if v else True,
                    },
                ).classes("flex-grow")
                label_input.props("outlined dense")

                expiry_input = ui.number(
                    label="Expiry (days)",
                    value=30,
                    min=1,
                    max=365,
                ).classes("w-32")
                expiry_input.props("outlined dense")

                async def create_token() -> None:
                    if not create_button.enabled:
                        return
                    create_button.disable()
                    try:
                        label = (label_input.value or "").strip()
                        if not label:
                            ui.notify("Reviewer label is required", type="negative")
                            return
                        expiry_days = int(expiry_input.value or 30)
                        await _create_review_token(label, expiry_days)
                        label_input.value = ""
                        await tokens.show_first_page()
                    finally:
                        create_button.enable()

                create_button = ui.button("Create", icon="add", on_click=create_token).props(
                    "color=primary"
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

        def setup(table: ui.table) -> None:
            table.add_slot("body-cell-status", _REVIEW_TOKEN_STATUS_SLOT)
            table.add_slot("body-cell-actions", _REVIEW_TOKEN_ACTIONS_SLOT)

            async def handle_revoke(e: Any) -> None:
                token_id = e.args.get("id")
                if not token_id:
                    return
                _open_revoke_token_dialog(
                    token_id=token_id,
                    token_label=e.args.get("label", ""),
                    on_revoked=tokens.reload,
                )

            table.on("revoke", handle_revoke)

        tokens = PagedTable(
            load_page,
            columns=_review_token_columns(),
            row_key="id",
            search_placeholder="Search review tokens by label",
            empty_message="No review tokens yet. Create one to get started.",
            error_message="Failed to load review tokens. Check server logs.",
            setup=setup,
        )
    await tokens.reload()


async def _show_token_created_dialog(magic_link: str) -> None:
    """Show one-time dialog with the magic link (shown only once)."""
    with ui.dialog().props("persistent") as dialog, ui.card().classes("w-full max-w-lg"):
        ui.label("Review Token Created").classes("text-lg font-bold mb-2")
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

            ui.button(icon="content_copy", on_click=copy_link).props("flat color=primary").tooltip(
                "Copy to clipboard"
            )
        ui.markdown("Send this link to the reviewer. It opens a sign-in page for them.").classes(
            "mt-4 text-sm text-gray-600"
        )
        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("Done", on_click=dialog.close).props("color=primary")
    dialog.open()


@in_page_client
async def _confirm_revoke_review_token(
    token_id: str,
    *,
    dialog: ui.dialog,
    on_revoked: Callable[[], Awaitable[None]],
) -> None:
    """Revoke a review token once the caller's admin session survives a re-check."""
    access = await admin_access()
    if access is None:
        return
    try:
        target = UUID(token_id)
        async with access.session() as session:
            success, message = await revoke_review_token(session, target)
        ui.notify(message, type="positive" if success else "negative")
        dialog.close()
        if success:
            await on_revoked()
    except Exception as exc:
        logger.error("Failed to revoke review token: %s", exc, exc_info=True)
        ui.notify("Failed to revoke token. Please try again.", type="negative")


def _open_revoke_token_dialog(
    *,
    token_id: str,
    token_label: str,
    on_revoked: Callable[[], Awaitable[None]],
) -> None:
    """Open confirmation dialog for token revocation."""

    async def do_revoke() -> None:
        await _confirm_revoke_review_token(token_id, dialog=dialog, on_revoked=on_revoked)

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        ui.label("Revoke Review Token").classes("text-lg font-bold mb-2")
        ui.label(f'Are you sure you want to revoke the token "{token_label}"?').classes("mb-2")
        ui.label("The link stops working and the reviewer's open sessions end.").classes(
            "text-sm text-gray-600 mb-4"
        )
        render_dialog_actions(
            on_confirm=do_revoke,
            on_cancel=dialog.close,
            confirm_label="Revoke",
            confirm_props="color=negative",
        )
    dialog.open()
