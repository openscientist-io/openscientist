"""Admin panel with the feedback users send and whether an admin has read it."""

import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

from nicegui import ui
from sqlalchemy import ColumnElement, Select, delete, func, select, true, union, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.approvals import (
    USER_CSV_HEADER,
    approval_status,
    csv_text,
    sign_in_providers,
    user_csv_cells,
    utc_text,
)
from openscientist.database.models import Job, User, UserFeedback
from openscientist.database.search import contains
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    CountedAction,
    format_relative_time,
    render_dialog_actions,
    render_empty_state,
    render_field_row,
    render_table_search,
)
from openscientist.webapp_components.components.paged_table import (
    NO_MATCH_MESSAGE,
    page_count,
)
from openscientist.webapp_components.utils import in_page_client
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedbackEntry:
    """One message and its sender, None once the sender's account is deleted,
    with the number of jobs the sender owns."""

    feedback: UserFeedback
    sender: User | None
    sender_jobs: int


FEEDBACK_PAGE_SIZE = 20

FEEDBACK_CSV_HEADER = (
    "Sent (UTC)",
    "Message",
    "Read (UTC)",
    "Read by",
    *USER_CSV_HEADER,
    "Jobs",
)

_STATUS_COLORS = {"Approved": "positive", "Pending": "warning", "Rejected": "negative"}


def _listed(search: str) -> ColumnElement[bool]:
    """The messages whose text or sender's name or email holds ``search``,
    every message for an empty ``search``. The two matches are separate
    selects so each one uses its own table's trigram index."""
    if not search:
        return true()
    return UserFeedback.id.in_(
        union(
            select(UserFeedback.id).where(contains(UserFeedback.message, search)),
            select(UserFeedback.id)
            .join(User, User.id == UserFeedback.user_id)
            .where(contains(User.name, search) | contains(User.email, search)),
        )
    )


def _feedback_query(search: str) -> Select[tuple[UserFeedback, User]]:
    """The messages listed for ``search`` with their senders, unread first
    and newest first within each group."""
    return (
        select(UserFeedback, User)
        .outerjoin(User, User.id == UserFeedback.user_id)
        .where(_listed(search))
        .order_by(
            UserFeedback.read_at.is_not(None), UserFeedback.created_at.desc(), UserFeedback.id
        )
    )


async def _jobs_per_owner(session: AsyncSession, owner_ids: Collection[UUID]) -> dict[UUID, int]:
    """The number of jobs each of ``owner_ids`` owns, absent for none."""
    counted = await session.execute(
        select(Job.owner_id, func.count(Job.id))
        .where(Job.owner_id.in_(owner_ids))
        .group_by(Job.owner_id)
    )
    return {owner_id: count for owner_id, count in counted.tuples() if owner_id is not None}


async def list_feedback(
    session: AsyncSession, *, search: str = "", offset: int, limit: int
) -> list[FeedbackEntry]:
    """One page of the messages listed for ``search`` with their senders."""
    rows = list(
        (await session.execute(_feedback_query(search).offset(offset).limit(limit))).tuples()
    )
    jobs = await _jobs_per_owner(session, {sender.id for _, sender in rows if sender is not None})
    return [
        FeedbackEntry(feedback, sender, jobs.get(sender.id, 0) if sender is not None else 0)
        for feedback, sender in rows
    ]


async def count_feedback(session: AsyncSession, search: str = "") -> tuple[int, int]:
    """The number of unread messages and of all messages listed for ``search``."""
    unread, total = (
        await session.execute(
            select(
                func.count(UserFeedback.id).filter(UserFeedback.read_at.is_(None)),
                func.count(UserFeedback.id),
            ).where(_listed(search))
        )
    ).one()
    return int(unread), int(total)


async def set_feedback_read(
    session: AsyncSession, feedback_id: UUID, *, read: bool, admin_id: UUID
) -> bool:
    """Mark one message read by ``admin_id``, or unread again. False when no
    message has ``feedback_id``."""
    result = await session.execute(
        update(UserFeedback)
        .where(UserFeedback.id == feedback_id)
        .values(read_at=func.now() if read else None, read_by=admin_id if read else None)
        .returning(UserFeedback.id)
    )
    await session.commit()
    return result.scalar_one_or_none() is not None


async def mark_listed_feedback_read(session: AsyncSession, search: str, admin_id: UUID) -> int:
    """Mark every unread message listed for ``search`` read by ``admin_id``,
    returning how many it marked."""
    result = await session.execute(
        update(UserFeedback)
        .where(UserFeedback.read_at.is_(None), _listed(search))
        .values(read_at=func.now(), read_by=admin_id)
        .returning(UserFeedback.id)
    )
    await session.commit()
    return len(result.all())


async def listed_feedback_ids(session: AsyncSession, search: str) -> list[UUID]:
    """The ids of every message listed for ``search``."""
    return list(await session.scalars(select(UserFeedback.id).where(_listed(search))))


async def delete_feedback(session: AsyncSession, feedback_ids: Collection[UUID]) -> int:
    """Delete the messages among ``feedback_ids``, returning how many still
    existed."""
    result = await session.execute(
        delete(UserFeedback).where(UserFeedback.id.in_(feedback_ids)).returning(UserFeedback.id)
    )
    await session.commit()
    return len(result.all())


async def feedback_csv(session: AsyncSession, search: str) -> str:
    """Every message listed for ``search`` as CSV in the panel's order, with
    the email of the admin who read it and its sender's account, blank once
    the account is deleted."""
    rows = list((await session.execute(_feedback_query(search))).tuples())
    sender_ids = {sender.id for _, sender in rows if sender is not None}
    providers = await sign_in_providers(session, sender_ids)
    jobs = await _jobs_per_owner(session, sender_ids)
    reader_ids = {feedback.read_by for feedback, _ in rows if feedback.read_by is not None}
    readers = dict(
        (await session.execute(select(User.id, User.email).where(User.id.in_(reader_ids))))
        .tuples()
        .all()
    )
    no_sender = ("",) * (len(USER_CSV_HEADER) + 1)
    return csv_text(
        FEEDBACK_CSV_HEADER,
        (
            (
                utc_text(feedback.created_at),
                feedback.message,
                utc_text(feedback.read_at),
                "" if feedback.read_by is None else readers.get(feedback.read_by, ""),
                *(
                    no_sender
                    if sender is None
                    else (
                        *user_csv_cells(sender, providers[sender.id]),
                        str(jobs.get(sender.id, 0)),
                    )
                ),
            )
            for feedback, sender in rows
        ),
    )


def message_count(count: int) -> str:
    """``count`` messages, in words."""
    return "1 message" if count == 1 else f"{count} messages"


def _sender_label(sender: User | None) -> str:
    if sender is None:
        return "Deleted user"
    return f"{sender.name} ({sender.email})"


def _render_sender_details(sender: User, jobs: int) -> None:
    status = approval_status(sender)
    ui.badge(status, color=_STATUS_COLORS[status])
    ui.label(f"Joined {format_relative_time(sender.created_at)}").classes(
        "text-sm text-gray-500"
    ).tooltip(sender.created_at.strftime("%Y-%m-%d"))
    ui.label("1 job" if jobs == 1 else f"{jobs} jobs").classes("text-sm text-gray-500")


def _render_feedback_card(
    entry: FeedbackEntry,
    on_toggle: Callable[[UUID, bool], Awaitable[None]],
    on_delete: Callable[[UUID], Awaitable[None]],
) -> None:
    feedback = entry.feedback
    sender = entry.sender
    unread = feedback.read_at is None
    with ui.card().classes("w-full gap-2" if unread else "w-full gap-2 opacity-70"):
        with ui.row().classes("w-full items-start gap-2 no-wrap"):
            with ui.row().classes("flex-1 min-w-0 items-center gap-x-3 gap-y-1"):
                if unread:
                    ui.badge("New", color="primary")
                ui.label(_sender_label(sender)).classes("font-medium break-words")
                if sender is not None:
                    _render_sender_details(sender, entry.sender_jobs)
                ui.label(f"Sent {feedback.created_at.strftime('%Y-%m-%d %H:%M')}").classes(
                    "text-sm text-gray-500"
                )
            with ui.row().classes("shrink-0 items-center gap-1 no-wrap"):
                ui.button(
                    icon="mark_email_read" if unread else "mark_email_unread",
                    on_click=partial(on_toggle, feedback.id, unread),
                ).props("flat dense round").tooltip(
                    "Mark as read" if unread else "Mark as unread"
                ).mark("mark-read" if unread else "mark-unread")
                ui.button(
                    icon="delete",
                    on_click=partial(
                        _confirm_delete,
                        "Delete this message?",
                        "It cannot be restored.",
                        "Delete message",
                        partial(on_delete, feedback.id),
                    ),
                ).props("flat dense round color=negative").tooltip("Delete").mark(
                    f"delete-feedback-{feedback.id}"
                )
        ui.label(feedback.message).classes("w-full whitespace-pre-wrap break-words")


def _confirm_delete(
    question: str, detail: str, confirm_label: str, on_confirm: Callable[[], Awaitable[None]]
) -> None:
    async def confirmed() -> None:
        dialog.close()
        await on_confirm()

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        ui.label(question).classes("text-lg font-bold")
        ui.label(detail).classes("text-sm text-gray-600")
        render_dialog_actions(
            on_confirm=confirmed,
            on_cancel=dialog.close,
            confirm_label=confirm_label,
            confirm_props="color=negative",
        )
    dialog.open()


async def render_feedback_panel(
    page_user_id: str, on_unread: Callable[[int], None] | None = None
) -> None:
    """Render the feedback panel for the admin ``page_user_id``, whose marks
    it records, with buttons beside the search box deleting, marking read and
    downloading every message listed. ``on_unread`` hears the unread count
    after every load."""
    search = ""
    with ui.column().classes("w-full gap-4"):
        summary = ui.label().classes("text-sm text-gray-600")
        with render_field_row():
            search_box = render_table_search(
                "Search feedback by message, sender name or email",
                on_search=lambda text: find(text),
            )
            with ui.row().classes("flex-1 items-center justify-end gap-2"):
                delete_button = CountedAction(
                    "delete-listed",
                    "delete",
                    "negative",
                    "Delete all listed messages",
                    lambda: confirm_delete_listed(),
                )
                read_button = CountedAction(
                    "mark-listed-read",
                    "mark_email_read",
                    "primary",
                    "Mark all listed messages as read",
                    lambda: mark_listed_read(),
                )
                export_button = CountedAction(
                    "export-feedback",
                    "download",
                    "primary",
                    "Download all listed messages with their senders as CSV",
                    lambda: export_listed(),
                )
        entries_container = ui.column().classes("w-full gap-3")
        pages = ui.pagination(1, 1, direction_links=True, on_change=lambda: load())
        pages.set_visibility(False)

    async def find(text: str) -> None:
        nonlocal search
        search = text.strip()
        if pages.value == 1:
            await load()
        else:
            pages.set_value(1)

    async def load() -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                unread, total = await count_feedback(session)
                listed_unread, listed = (
                    await count_feedback(session, search) if search else (unread, total)
                )
                last_page = page_count(listed, FEEDBACK_PAGE_SIZE)
                page = min(pages.value or 1, last_page)
                entries = await list_feedback(
                    session,
                    search=search,
                    offset=(page - 1) * FEEDBACK_PAGE_SIZE,
                    limit=FEEDBACK_PAGE_SIZE,
                )
        except Exception:
            logger.exception("Error loading feedback")
            entries_container.clear()
            with entries_container:
                render_alert_banner(
                    title="Error",
                    message="Failed to load feedback. Check server logs.",
                    severity="error",
                )
            return
        summary.set_text(f"{unread} unread of {total}")
        search_box.set_visibility(total > 0)
        delete_button.show(listed)
        read_button.show(listed_unread)
        export_button.show(listed)
        if on_unread is not None:
            on_unread(unread)
        pages.max = last_page
        pages.set_visibility(last_page > 1)
        if pages.value != page:
            pages.set_value(page)
        entries_container.clear()
        with entries_container:
            if not entries:
                render_empty_state(NO_MATCH_MESSAGE if search else "No feedback yet.")
            for entry in entries:
                _render_feedback_card(entry, toggle, remove)

    @in_page_client
    async def toggle(feedback_id: UUID, read: bool) -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                found = await set_feedback_read(
                    session, feedback_id, read=read, admin_id=UUID(page_user_id)
                )
        except Exception:
            logger.exception("Failed to change the read state of feedback %s", feedback_id)
            ui.notify("Failed to update the message. Please try again.", type="negative")
            return
        if not found:
            ui.notify("This message no longer exists", type="warning")
        await load()

    async def deleted(feedback_ids: Collection[UUID], what: str) -> int | None:
        """Delete ``feedback_ids``, None after a failure the admin is told of
        as failing to delete ``what``."""
        access = await admin_access()
        if access is None:
            return None
        try:
            async with access.session() as session:
                return await delete_feedback(session, feedback_ids)
        except Exception:
            logger.exception("Failed to delete feedback %s", feedback_ids)
            ui.notify(f"Failed to delete {what}. Please try again.", type="negative")
            return None

    @in_page_client
    async def remove(feedback_id: UUID) -> None:
        count = await deleted([feedback_id], "the message")
        if count is None:
            return
        if count:
            ui.notify("Message deleted", type="positive")
        else:
            ui.notify("This message no longer exists", type="warning")
        await load()

    @in_page_client
    async def remove_listed(feedback_ids: list[UUID]) -> None:
        count = await deleted(feedback_ids, "the messages")
        if count is None:
            return
        ui.notify(f"Deleted {message_count(count)}", type="positive" if count else "info")
        await load()

    async def confirm_delete_listed() -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                feedback_ids = await listed_feedback_ids(session, search)
        except Exception:
            logger.exception("Failed to list feedback to delete")
            ui.notify("Failed to load the messages. Please try again.", type="negative")
            return
        if not feedback_ids:
            await load()
            return
        count = message_count(len(feedback_ids))
        _confirm_delete(
            f"Delete {count}?",
            "They cannot be restored.",
            f"Delete {count}",
            partial(remove_listed, feedback_ids),
        )

    async def mark_listed_read() -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                marked = await mark_listed_feedback_read(session, search, UUID(page_user_id))
        except Exception:
            logger.exception("Failed to mark the listed feedback read")
            ui.notify("Failed to mark the messages read. Please try again.", type="negative")
            return
        ui.notify(f"Marked {message_count(marked)} as read", type="positive" if marked else "info")
        await load()

    async def export_listed() -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                text = await feedback_csv(session, search)
        except Exception:
            logger.exception("Failed to export feedback")
            ui.notify("Failed to export the messages. Check server logs.", type="negative")
            return
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        # The byte order mark makes spreadsheets read the names as UTF-8.
        ui.download.content(
            text.encode("utf-8-sig"), f"openscientist-feedback-{day}.csv", "text/csv"
        )

    await load()
