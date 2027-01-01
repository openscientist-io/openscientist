"""Share and bin dialogs for jobs."""

import asyncio
import logging
import textwrap
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

from nicegui import ui
from nicegui.events import ValueChangeEventArguments
from sqlalchemy import String, delete, select

from openscientist.auth import get_current_user_id
from openscientist.database.models import Job, JobShare, User
from openscientist.database.session import get_admin_session, thread_safe_user_session
from openscientist.datasets import datasets_lacking
from openscientist.job.types import FINISH_EARLY_STATUSES, STOPPED_BY_USER, JobInfo, JobStatus
from openscientist.share_service import (
    dataset_share_notice,
    find_share_target_by_email,
    job_public_refusal,
    job_shares_page,
)
from openscientist.webapp_components.components.badges import render_job_id_badge
from openscientist.webapp_components.components.common import (
    counted,
    render_dialog_actions,
    render_field_row,
    render_search_actions,
)
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    TickedAction,
    shown_from,
)
from openscientist.webapp_components.utils.client_guard import in_page_client
from openscientist.webapp_components.utils.permissions import (
    current_job_access,
    revalidate_session,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from openscientist.job_manager import JobManager


def render_dialog_title(dialog: ui.dialog, title: str) -> ui.label:
    """The visible title of ``dialog``, which screen readers announce as its name."""
    label = ui.label(title)
    dialog.props(f"aria-labelledby={label.html_id}")
    return label


def render_row_names(names: Sequence[str]) -> None:
    """The names of the rows a dialog acts on, in a list that scrolls once it is long."""
    with (
        ui.list()
        .props("dense bordered separator tabindex=0")
        .classes("w-full max-h-64 shrink-0 overflow-y-auto mb-2")
    ):
        for name in names:
            with ui.item(), ui.item_section():
                ui.item_label(name).classes("line-clamp-3 wrap-anywhere")


def open_confirm_dialog(
    *,
    title: str,
    question: str,
    detail: str,
    confirm_label: str,
    run: Callable[[], Awaitable[None]],
    confirm_props: str = "color=negative",
    items: Sequence[str] = (),
    typed: str = "",
) -> None:
    """Ask before ``run`` changes rows, listing ``items``, the names of those rows.

    ``typed`` is a text to type before confirming, as in ``render_dialog_actions``.
    """

    async def confirm() -> None:
        dialog.close()
        await run()

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        render_dialog_title(dialog, title).classes("text-lg font-bold mb-2")
        ui.label(question).classes("mb-2")
        if items:
            render_row_names(items)
        ui.label(detail).classes("text-sm text-gray-600 mb-4")
        render_dialog_actions(
            on_confirm=confirm,
            on_cancel=dialog.close,
            confirm_label=confirm_label,
            confirm_props=confirm_props,
            typed=typed,
        )
    dialog.open()


def notify_outcome(done: str, undone: str, stayed: Sequence[str]) -> None:
    """Tell what an action on several rows did, ``done`` being empty when it
    did nothing, and ``undone`` with the names of the rows that ``stayed``."""
    if not stayed:
        ui.notify(done, type="positive")
        return
    names = ", ".join(f'"{textwrap.shorten(name, 80, placeholder="...")}"' for name in stayed)
    ui.notify(
        ". ".join(filter(None, [done, f"{undone} {names}"])),
        type="warning" if done else "negative",
        multi_line=True,
        timeout=0,
        close_button="Close",
    )


async def change_each[Key](
    names: Mapping[Key, str],
    change: Callable[[Key], Awaitable[bool]],
    *,
    done: Callable[[int], str],
    undone: str,
) -> int:
    """Apply ``change`` to each row of ``names``, the rows' names by key, and
    return how many it changed.

    A row it refuses or fails on never stops the others. The outcome is told
    with ``done`` of the number changed, and with ``undone`` before the names
    of the rows that stayed.
    """
    stayed = []
    for key, name in names.items():
        try:
            changed = await change(key)
        except Exception:
            logger.exception("Failed to change row %s", key)
            changed = False
        if not changed:
            stayed.append(name)
    count = len(names) - len(stayed)
    notify_outcome(done(count) if count else "", undone, stayed)
    return count


async def owned_jobs_for_caller(job_ids: Sequence[str], current_user_id: str | None) -> list[Job]:
    """The jobs among ``job_ids`` the caller owns, newest first, checked
    against the database.

    An id that is no id, a missing job and another user's job are all left out.
    """
    if not current_user_id:
        return []
    job_uuids = []
    for job_id in job_ids:
        try:
            job_uuids.append(UUID(job_id))
        except ValueError:
            continue
    async with get_admin_session() as session:
        owned = await session.scalars(
            select(Job)
            .where(Job.id.in_(job_uuids), Job.owner_id == UUID(current_user_id))
            .order_by(Job.created_at.desc(), Job.id)
        )
        return list(owned)


async def owned_job_for_caller(job_id: str, current_user_id: str | None) -> Job | None:
    """The job if the caller owns it, as ``owned_jobs_for_caller`` checks."""
    return next(iter(await owned_jobs_for_caller([job_id], current_user_id)), None)


async def _load_job_shares(
    job_id: str, current_user_id: str | None, search: str, offset: int, limit: int
) -> TablePage:
    """The page of share rows of a job the caller owns, by recipient email,
    and no rows otherwise."""
    job = await owned_job_for_caller(job_id, current_user_id)
    if job is None or current_user_id is None:
        return TablePage([], 0)
    shares, total = await job_shares_page(UUID(job_id), search=search, offset=offset, limit=limit)
    rows = []
    for share, target_user in shares:
        lacking = (
            await datasets_lacking(UUID(current_user_id), job.id, target_user.id)
            if job.dataset_access == "picked"
            else []
        )
        rows.append(
            {
                "id": str(share.id),
                "name": target_user.name,
                "email": target_user.email,
                "permission": share.permission_level,
                "dataset_notice": (
                    f"Hidden from them until they get access to {', '.join(lacking)}"
                    if lacking
                    else ""
                ),
            }
        )
    return TablePage(rows, total)


_SHARE_COLUMNS: list[dict[str, Any]] = [
    {
        "name": "user",
        "label": "User",
        "field": "email",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {"name": "permission", "label": "Permission", "field": "permission", "align": "center"},
]

_SHARE_USER_SLOT = r"""
<q-td :props="props">
  <div class="text-weight-bold">{{ props.row.name }}</div>
  <div class="text-xs text-grey-7">{{ props.row.email }}</div>
  <div v-if="props.row.dataset_notice" class="text-xs text-orange-9">
    {{ props.row.dataset_notice }}
  </div>
</q-td>
"""

_SHARE_PERMISSION_SLOT = r"""
<q-td :props="props">
  <q-badge color="blue" :label="props.value" />
</q-td>
"""


def _share_table(job_id: str, on_revoke: Callable[[list[str]], Awaitable[None]]) -> PagedTable:
    """The paged list of the job's shares, with a button revoking the ticked ones."""

    async def load_page(search: str, offset: int, limit: int) -> TablePage:
        return await _load_job_shares(job_id, get_current_user_id(), search, offset, limit)

    def setup(table: ui.table) -> None:
        table.add_slot("body-cell-user", _SHARE_USER_SLOT)
        table.add_slot("body-cell-permission", _SHARE_PERMISSION_SLOT)

    with render_search_actions() as actions:
        revoke_button = TickedAction(
            "revoke-shares", "delete", "negative", "Revoke the ticked shares", on_revoke
        )
    return PagedTable(
        load_page,
        columns=_SHARE_COLUMNS,
        row_key="id",
        search_placeholder="Search shares by name or email",
        empty="No shares yet",
        error_message="Failed to load shares",
        marker="share-list",
        setup=setup,
        dense=True,
        selection="multiple",
        ticked_actions=[revoke_button],
        beside_search=actions,
    )


async def _revoke_shares(job_id: str, share_ids: Sequence[str]) -> int:
    """Revoke the shares of the job among ``share_ids``, returning how many there were."""
    async with get_admin_session() as session:
        revoked = await session.scalars(
            delete(JobShare)
            .where(JobShare.job_id == UUID(job_id), JobShare.id.cast(String).in_(share_ids))
            .returning(JobShare.id)
        )
        count = len(revoked.all())
        await session.commit()
    return count


async def _share_with_user(
    job_id: str,
    email: str,
    permission_level: str,
    current_user_id: str,
) -> tuple[bool, str]:
    """Create or update share with target user email."""
    async with get_admin_session() as session:
        job_obj = await session.get(Job, UUID(job_id))
        if not job_obj or str(job_obj.owner_id) != current_user_id:
            return False, "Only the job owner can share this job"
        target = await session.execute(select(User).where(User.email == email))
        target_user = target.scalar_one_or_none()
        if not target_user:
            return False, f"User '{email}' not found"
        if str(target_user.id) == current_user_id:
            return False, "Cannot share with yourself"

        lacking = await datasets_lacking(UUID(current_user_id), job_obj.id, target_user.id)
        notice = dataset_share_notice(
            target_user.name or email, lacking, picked=job_obj.dataset_access == "picked"
        )
        if job_obj.dataset_access == "picked" and lacking:
            return False, notice

        existing = await session.execute(
            select(JobShare).where(
                JobShare.job_id == UUID(job_id),
                JobShare.shared_with_user_id == target_user.id,
            )
        )
        existing_share = existing.scalar_one_or_none()
        if existing_share:
            existing_share.permission_level = permission_level
        else:
            session.add(
                JobShare(
                    job_id=UUID(job_id),
                    shared_with_user_id=target_user.id,
                    permission_level=permission_level,
                )
            )
        await session.commit()
    return True, notice or f"Shared with {email}"


async def _load_job_public_state(job_id: str) -> tuple[bool, str | None]:
    """The job's public flag and owner id, read through the admin session."""
    async with get_admin_session() as session:
        job_obj = await session.get(Job, UUID(job_id))
    if job_obj is None:
        return False, None
    return bool(job_obj.is_public), str(job_obj.owner_id) if job_obj.owner_id else None


async def _set_job_public_from_ui(
    job_id: str, is_public: bool, current_user_id: str
) -> tuple[bool, str]:
    """Change a job's public visibility after checking ownership."""
    async with get_admin_session() as session:
        job_obj = await session.get(Job, UUID(job_id))
        if not job_obj or str(job_obj.owner_id) != current_user_id:
            return False, "Only the job owner can change its visibility"
        if is_public:
            async with thread_safe_user_session(UUID(current_user_id)) as user_session:
                reason = await job_public_refusal(user_session, job_obj)
            if reason:
                return False, reason
        job_obj.is_public = is_public
        await session.commit()
    if is_public:
        return True, "Any signed-in user with the link can now view this job"
    return True, "This job is private again"


def _render_selected_share_user(
    selected_user_container: ui.element,
    email: str,
    name: str,
    clear_selection: Callable[[], None],
) -> None:
    """Render selected user card above permission row."""
    selected_user_container.clear()
    with selected_user_container, ui.row().classes("items-center gap-2 p-2 bg-blue-50 rounded"):
        ui.icon("person", color="primary")
        with ui.column().classes("gap-0"):
            ui.label(name).classes("font-bold text-sm")
            ui.label(email).classes("text-xs text-gray-600")
        ui.button(icon="close", on_click=clear_selection).props(
            'flat dense round size=xs aria-label="Remove selected user"'
        )


class _ShareDialogController:
    """Controller for share dialog state and actions."""

    def __init__(
        self,
        job_id: str,
        shares: PagedTable,
        public_switch: ui.switch,
        email_input: ui.input,
        selected_user_container: ui.element,
        share_action_row: ui.element,
        permission_select: ui.select,
        public_reason: ui.label | None = None,
    ) -> None:
        self.job_id = job_id
        self.shares = shares
        self.public_switch = public_switch
        self.public_reason = public_reason
        self._syncing_public_switch = False
        self._public_lock = asyncio.Lock()
        self._waiting_public_changes = 0
        self.email_input = email_input
        self.selected_user_container = selected_user_container
        self.share_action_row = share_action_row
        self.permission_select = permission_select
        self.selected_user_state: dict[str, str | None] = {"email": None, "name": None}

    async def refresh_public_switch(self) -> None:
        """Show the job's stored visibility to the owner, or hide it otherwise."""
        async with self._public_lock:
            await self._show_stored_visibility()

    async def _show_stored_visibility(self) -> None:
        try:
            is_public, owner_id = await _load_job_public_state(self.job_id)
        except Exception as exc:
            logger.error("Failed to load job visibility: %s", exc, exc_info=True)
            return
        current_user_id = get_current_user_id()
        self.public_switch.visible = owner_id is not None and owner_id == current_user_id
        reason = ""
        if self.public_switch.visible:
            job = await owned_job_for_caller(self.job_id, current_user_id)
            if job is not None and current_user_id is not None:
                async with thread_safe_user_session(UUID(current_user_id)) as session:
                    reason = await job_public_refusal(session, job)
        self.public_switch.set_enabled(not reason)
        if self.public_reason is not None:
            self.public_reason.set_text(reason)
            self.public_reason.set_visibility(bool(reason))
        if self._waiting_public_changes:
            return  # the switch already shows a newer choice, about to be saved
        self._syncing_public_switch = True
        try:
            self.public_switch.value = is_public
        finally:
            self._syncing_public_switch = False

    def on_public_switch(
        self, event: ValueChangeEventArguments[bool | None]
    ) -> Awaitable[None] | None:
        """Save the switch's new value unless the dialog itself set it.

        NiceGUI runs an async handler only after the assignment has returned,
        so this check has to be synchronous.
        """
        return None if self._syncing_public_switch else self.on_public_change(event)

    @in_page_client
    async def on_public_change(self, event: Any) -> None:
        """Persist a visibility change made with the switch, after any earlier one."""
        self._waiting_public_changes += 1
        async with self._public_lock:
            self._waiting_public_changes -= 1
            await self._save_public_change(bool(event.value))

    async def _save_public_change(self, is_public: bool) -> None:
        try:
            current_user_id = get_current_user_id()
            if not current_user_id:
                ui.notify("You must be signed in to change visibility", type="negative")
                return
            access = await current_job_access(self.job_id, current_user_id)
            if access is None or not access.is_owner:
                ui.notify("Only the job owner can change its visibility", type="negative")
                return
            success, message = await _set_job_public_from_ui(
                self.job_id, is_public, current_user_id
            )
            ui.notify(message, type="positive" if success else "negative")
        except Exception as exc:
            logger.error("Failed to change job visibility: %s", exc, exc_info=True)
            ui.notify("Error changing visibility", type="negative")
        await self._show_stored_visibility()

    def clear_selection(self) -> None:
        """Clear selected share target and show the email input again."""
        self.selected_user_state["email"] = None
        self.selected_user_state["name"] = None
        self.selected_user_container.clear()
        self.share_action_row.classes(add="hidden")
        self.email_input.visible = True
        self.email_input.value = ""

    def select_user(self, email: str, name: str) -> None:
        """Select the looked-up user and reveal share controls."""
        self.selected_user_state["email"] = email
        self.selected_user_state["name"] = name
        self.email_input.visible = False
        _render_selected_share_user(self.selected_user_container, email, name, self.clear_selection)
        self.share_action_row.classes(remove="hidden")

    async def prepare_opening(self) -> None:
        """Forget the last typed email or selected user and load the stored shares."""
        self.clear_selection()
        self.shares.clear_selection()
        await self.refresh_shares()

    async def refresh_shares(self) -> None:
        """Reload current shares list and visibility from the database."""
        await self.refresh_public_switch()
        await self.shares.reload()

    @in_page_client
    async def revoke_shares(self, share_ids: list[str]) -> None:
        """Revoke the ticked shares and refresh the list."""
        try:
            current_user_id = get_current_user_id()
            if not current_user_id:
                ui.notify("You must be signed in to revoke shares", type="negative")
                return
            access = await current_job_access(self.job_id, current_user_id)
            if access is None or not access.is_owner:
                ui.notify("Only the job owner can revoke shares", type="negative")
                return
            revoked = await _revoke_shares(self.job_id, share_ids)
            if revoked:
                ui.notify(f"Revoked {counted(revoked, 'share')}", type="positive")
            else:
                ui.notify("No ticked share is left to revoke", type="info")
            self.shares.clear_selection()
            await self.refresh_shares()
        except Exception as exc:
            logger.error("Failed to revoke shares: %s", exc, exc_info=True)
            ui.notify("Error revoking shares", type="negative")

    async def _caller_may_share(self) -> bool:
        """Whether the caller is still signed in as the page's user and still
        approved, re-read from the database, notifying the refusal otherwise.

        The dialog asks before resolving any email, so an account that lost
        its approval while the page stayed open learns nothing about which
        accounts exist.
        """
        caller = await revalidate_session()
        if caller is None or caller["user_id"] != get_current_user_id():
            ui.notify("You must be signed in to share jobs", type="negative")
            return False
        if not caller["can_start_jobs"]:
            ui.notify("Your account is pending administrator approval", type="negative")
            return False
        return True

    @in_page_client
    async def add_user(self) -> None:
        """Look up the typed email exactly and reveal the share controls for a match."""
        email = (self.email_input.value or "").strip()
        try:
            if not await self._caller_may_share():
                return
            target = await find_share_target_by_email(
                email,
                admin_session_factory=get_admin_session,
            )
        except Exception as exc:
            logger.error("Failed to look up share target: %s", exc, exc_info=True)
            ui.notify("Error looking up user", type="negative")
            return
        if target is None:
            ui.notify("No account uses that email", type="warning")
            return
        current_user_id = get_current_user_id()
        job = await owned_job_for_caller(self.job_id, current_user_id)
        if job is None or current_user_id is None:
            ui.notify("Only the job owner can share this job", type="negative")
            return
        lacking = await datasets_lacking(UUID(current_user_id), job.id, target.id)
        notice = dataset_share_notice(
            target.name or target.email, lacking, picked=job.dataset_access == "picked"
        )
        if lacking and job.dataset_access == "picked":
            ui.notify(notice, type="negative")
            return
        self.select_user(target.email, target.name or target.email)
        if notice:
            with self.selected_user_container:
                ui.label(notice).classes("text-xs text-gray-600")

    @in_page_client
    async def do_share(self) -> None:
        """Create/update share for selected user and refresh list."""
        email = self.selected_user_state["email"]
        if not email:
            ui.notify("Select a user first", type="warning")
            return
        try:
            if not await self._caller_may_share():
                return
            current_user_id = get_current_user_id()
            if not current_user_id:
                ui.notify("You must be signed in to share jobs", type="negative")
                return
            access = await current_job_access(self.job_id, current_user_id)
            if access is None or not access.is_owner:
                ui.notify("Only the job owner can share this job", type="negative")
                return
            success, message = await _share_with_user(
                self.job_id,
                email,
                self.permission_select.value,
                current_user_id,
            )
            ui.notify(message, type="positive" if success else "negative")
            if success:
                self.clear_selection()
                await self.refresh_shares()
        except Exception as exc:
            logger.error("Failed to share job: %s", exc, exc_info=True)
            ui.notify("Error sharing job", type="negative")


class PreparedDialog:
    """A dialog that loads its content before it opens, so it never shows
    up empty and fills in a moment later."""

    def __init__(self, dialog: ui.dialog, prepare: Callable[[], Awaitable[None]]) -> None:
        self.dialog = dialog
        self._prepare = prepare

    async def open(self) -> None:
        """Load the dialog's content, then open it."""
        await self._prepare()
        self.dialog.open()


def render_share_dialog(job_id: str) -> PreparedDialog:
    """Create a share dialog for a job.

    Its ``open`` loads the share list and the job's visibility before the
    dialog becomes visible.
    """
    with ui.dialog() as dialog, ui.card().classes("w-[600px]"):
        with ui.row().classes("items-center gap-2 mb-4"):
            render_dialog_title(dialog, "Share Job").classes("text-h6")
            render_job_id_badge(job_id)

        with ui.column().classes("w-full gap-0 mb-2"):
            public_switch = ui.switch("Anyone signed in can view this job")
            public_reason = ui.label("").classes("text-xs text-orange-700")
            public_reason.set_visibility(False)
            ui.label(
                "Readers see the report, findings and job files, but not your uploaded "
                "inputs, chat or costs. Outputs printed from the data become visible."
            ).classes("text-xs text-gray-600")

        ui.label("Current Shares").classes("text-subtitle2 font-bold")

        async def revoke(share_ids: list[str]) -> None:
            await controller.revoke_shares(share_ids)

        shares = _share_table(job_id, revoke)
        ui.separator()
        ui.label("Add New Share").classes("text-subtitle2 font-bold mb-2")
        with render_field_row():
            email_input = ui.input("Email", placeholder="user@example.com").classes("flex-grow")
            email_input.props("outlined dense")
            add_button = ui.button("Add", icon="person_search").props("color=primary")
        selected_user_container = ui.column().classes("w-full")
        share_action_row = render_field_row().classes("hidden")

        with share_action_row:
            permission_select = ui.select(
                ["view", "edit"], value="view", label="Permission Level"
            ).classes("min-w-32")
            permission_select.props("outlined dense")

        controller = _ShareDialogController(
            job_id=job_id,
            shares=shares,
            public_switch=public_switch,
            public_reason=public_reason,
            email_input=email_input,
            selected_user_container=selected_user_container,
            share_action_row=share_action_row,
            permission_select=permission_select,
        )
        add_button.on_click(controller.add_user)
        public_switch.on_value_change(controller.on_public_switch)
        with share_action_row:
            ui.button("Share", icon="person_add", on_click=controller.do_share).props(
                "color=primary"
            )

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Close", on_click=dialog.close)

    return PreparedDialog(dialog, controller.prepare_opening)


_Callback = Callable[[], None | Awaitable[None]]


async def _run_callback(callback: _Callback | None) -> None:
    if callback is not None:
        result = callback()
        if result is not None:
            await result


async def _caller_owns(job_id: str, action: str) -> bool:
    """Whether the signed-in caller owns the job, telling them when not."""
    current_user_id = get_current_user_id()
    access = await current_job_access(job_id, current_user_id) if current_user_id else None
    if access is None or not access.is_owner:
        ui.notify(f"Only the job owner can {action} this job", type="negative")
        return False
    return True


async def _end_and_delete(job_id: str, job_manager: "JobManager") -> None:
    """Delete the job, cancelling it first when it has not ended."""
    job_info = await job_manager.get_job(job_id)
    if job_info and job_info.status in job_manager.ACTIVE_STATUSES:
        await job_manager.cancel_job(job_id)
    await job_manager.delete_job(job_id)


@in_page_client
async def _delete_jobs(
    questions: dict[str, str], job_manager: "JobManager", on_deleted: _Callback
) -> None:
    """Delete the jobs in ``questions``, their research questions by id,
    checking for each that the caller owns it and naming those that stayed."""
    current_user_id = get_current_user_id()

    async def delete_owned(job_id: str) -> bool:
        access = await current_job_access(job_id, current_user_id) if current_user_id else None
        if access is None or not access.is_owner:
            return False
        await _end_and_delete(job_id, job_manager)
        return True

    await change_each(
        questions,
        delete_owned,
        done=lambda count: f"Deleted {counted(count, 'job')}",
        undone="Could not delete",
    )
    await _run_callback(on_deleted)


def _open_delete_question(
    jobs: Sequence[Job], job_manager: "JobManager", run: Callable[[], Awaitable[None]]
) -> None:
    """Ask before ``run`` deletes ``jobs``, saying which are cancelled first."""
    active = sum(JobStatus(job.status) in job_manager.ACTIVE_STATUSES for job in jobs)
    one = len(jobs) == 1
    if not active:
        ending = ""
    elif one:
        ending = "It has not ended and will be cancelled first. "
    else:
        ending = (
            f"{active} of them {'has' if active == 1 else 'have'} not ended and will be "
            "cancelled first. "
        )
    lost = (
        "The report, findings, chat and files are deleted for everyone who can see the job."
        if one
        else "Their reports, findings, chats and files are deleted for everyone who can see them."
    )
    count = counted(len(jobs), "job")
    open_confirm_dialog(
        title="Delete job" if one else "Delete jobs",
        question="Delete this job with all its findings?"
        if one
        else f"Delete these {count} with all their findings?",
        items=[job.research_question for job in jobs],
        detail=f"{ending}{lost} This cannot be undone.",
        confirm_label=f"Delete {count}",
        run=run,
    )


async def open_delete_jobs_dialog(
    job_ids: Sequence[str], job_manager: "JobManager", *, on_changed: _Callback
) -> None:
    """Ask before deleting the jobs among ``job_ids`` the caller owns, or
    offer the ways to end a single one that has not ended.

    ``on_changed`` runs once jobs were ended or deleted, and at once when the
    caller owns none of them.
    """
    jobs = await owned_jobs_for_caller(job_ids, get_current_user_id())
    if not jobs:
        await _run_callback(on_changed)
        return
    if len(jobs) == 1 and JobStatus(jobs[0].status) in job_manager.ACTIVE_STATUSES:
        await open_delete_dialog(
            str(jobs[0].id), job_manager, on_deleted=on_changed, on_ended=on_changed
        )
        return
    questions = {str(job.id): job.research_question for job in jobs}
    _open_delete_question(
        jobs, job_manager, partial(_delete_jobs, questions, job_manager, on_changed)
    )


@in_page_client
async def _ask_to_delete_job(
    job_id: str, job_manager: "JobManager", on_deleted: _Callback | None
) -> None:
    """Ask the owner of the job before deleting it, as the job stands now."""
    job = await owned_job_for_caller(job_id, get_current_user_id())
    if job is None:
        ui.notify("Only the job owner can delete this job", type="negative")
        return
    _open_delete_question(
        [job], job_manager, partial(confirm_delete_job, job_id, job_manager, on_deleted)
    )


@in_page_client
async def confirm_delete_job(
    job_id: str, job_manager: "JobManager", on_deleted: _Callback | None
) -> None:
    """Delete a job (cancelling it first when active) as its current owner."""
    try:
        current_user_id = get_current_user_id()
        if not current_user_id:
            ui.notify("You must be signed in to delete jobs", type="negative")
            return
        access = await current_job_access(job_id, current_user_id)
        if access is None or not access.is_owner:
            ui.notify("Only the job owner can delete this job", type="negative")
            return

        await _end_and_delete(job_id, job_manager)
    except ValueError:
        ui.notify("Invalid job or job cannot be deleted in its current state.", type="negative")
        return
    except Exception as e:
        logger.error("Failed to delete job %s: %s", job_id, e, exc_info=True)
        ui.notify("Failed to delete job. Please try again.", type="negative")
        return
    short_id = job_id[-8:] if len(job_id) > 8 else job_id
    ui.notify(f"Job {short_id} deleted successfully", type="positive")
    await _run_callback(on_deleted)


@in_page_client
async def confirm_stop_job(
    job_id: str, job_manager: "JobManager", on_ended: _Callback | None, dialog: ui.dialog
) -> None:
    """Ask the job to stop iterating and write its report, as its owner."""
    dialog.close()
    if not await _caller_owns(job_id, "stop"):
        return
    try:
        await job_manager.finish_early(job_id, STOPPED_BY_USER)
    except ValueError as e:
        ui.notify(str(e), type="warning")
        return
    except Exception as e:
        logger.error("Failed to stop job %s: %s", job_id, e, exc_info=True)
        ui.notify("Failed to stop the job. Please try again.", type="negative")
        return
    ui.notify("The job stops and writes its report next", type="positive")
    await _run_callback(on_ended)


@in_page_client
async def confirm_cancel_job(
    job_id: str, job_manager: "JobManager", on_ended: _Callback | None, dialog: ui.dialog
) -> None:
    """Cancel the job without a report, as its owner."""
    dialog.close()
    if not await _caller_owns(job_id, "cancel"):
        return
    try:
        await job_manager.cancel_job(job_id)
    except ValueError:
        ui.notify("This job has already ended.", type="warning")
        return
    except Exception as e:
        logger.error("Failed to cancel job %s: %s", job_id, e, exc_info=True)
        ui.notify("Failed to cancel the job. Please try again.", type="negative")
        return
    ui.notify("Job cancelled", type="positive")
    await _run_callback(on_ended)


def _render_dialog_header(title: str, job_id: str, dialog: ui.dialog) -> None:
    with ui.row().classes("w-full items-center no-wrap gap-2"):
        render_dialog_title(dialog, title).classes("text-subtitle1 font-bold")
        render_job_id_badge(job_id)
        ui.space()
        ui.button(icon="close", on_click=dialog.close).props(
            "flat round dense size=sm color=grey-7 aria-label=Close"
        )


def _render_choice(
    icon: str, color: str, title: str, caption: str, on_click: _Callback | None
) -> None:
    """One row of the bin popup, marked ``bin-<icon>`` and greyed out when
    ``on_click`` is None."""
    item = ui.item(on_click=on_click) if on_click is not None else ui.item()
    item.mark(f"bin-{icon}").set_enabled(on_click is not None)
    with item.props("dense").classes("rounded-borders px-2 py-1"):
        with ui.item_section().props("avatar").classes("min-w-0 pr-3"):
            ui.icon(icon, color=color)
        with ui.item_section():
            ui.item_label(title).classes("font-medium")
            ui.item_label(caption).props("caption")


def _render_stop_choice(job: JobInfo, on_stop: _Callback) -> None:
    """The Stop and write report row, absent before the job starts iterating."""
    if job.status is JobStatus.GENERATING_REPORT:
        caption = "The report is already being written."
    elif job.status not in FINISH_EARLY_STATUSES:
        return
    elif job.stop_request is not None:
        _render_choice("stop_circle", "primary", "Stopping...", "The report is written next.", None)
        return
    elif job.status is JobStatus.RUNNING:
        caption = "Cut this iteration short and write the report from the findings so far."
    else:
        caption = "Skip the remaining iterations and write the report from the findings so far."
    _render_choice(
        "stop_circle",
        "primary",
        "Stop and write report",
        caption,
        on_stop if job.can_finish_early else None,
    )


@in_page_client
async def open_delete_dialog(
    job_id: str,
    job_manager: "JobManager",
    on_deleted: _Callback | None = None,
    on_ended: _Callback | None = None,
) -> None:
    """Ask before deleting an ended job, and offer a job that has not ended the
    ways to end it as well, in the bin popup.

    Deleting an active job cancels it first. ``on_ended`` runs once the job is
    asked to stop or is cancelled.
    """
    job = await job_manager.get_job(job_id)
    if job is None or job.status not in job_manager.ACTIVE_STATUSES:
        await _ask_to_delete_job(job_id, job_manager, on_deleted)
        return

    async def delete() -> None:
        dialog.close()
        await _ask_to_delete_job(job_id, job_manager, on_deleted)

    async def stop() -> None:
        await confirm_stop_job(job_id, job_manager, on_ended, dialog)

    async def cancel() -> None:
        await confirm_cancel_job(job_id, job_manager, on_ended, dialog)

    with ui.dialog() as dialog, ui.card().classes("w-[34rem] max-w-full gap-1 px-3 py-2"):
        _render_dialog_header("End or delete job", job_id, dialog)
        with ui.list().props("separator").classes("w-full"):
            _render_stop_choice(job, stop)
            _render_choice(
                "cancel",
                "negative",
                "Cancel without report",
                "End the job now and discard the report being written."
                if job.status is JobStatus.GENERATING_REPORT
                else "End the job now. Its findings stay on this page.",
                cancel,
            )
            _render_choice(
                "delete",
                "negative",
                "Delete",
                "Cancel the job and permanently delete it with all its findings.",
                delete,
            )
    dialog.open()
