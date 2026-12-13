"""Admin panel with the feedback users send and whether an admin has read it."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from uuid import UUID

from nicegui import ui
from sqlalchemy import Select, delete, func, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import User, UserFeedback
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    render_dialog_actions,
    render_empty_state,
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
    """One message and its sender, None once the sender's account is deleted."""

    feedback: UserFeedback
    sender: User | None


FEEDBACK_PAGE_SIZE = 20


def _feedback_query(search: str) -> Select[tuple[UserFeedback, User]]:
    """The messages whose text or sender's name or email holds ``search``,
    with their senders. The two matches are separate selects so each one
    uses its own table's trigram index."""
    listed = select(UserFeedback, User).outerjoin(User, User.id == UserFeedback.user_id)
    if search:
        matching = union(
            select(UserFeedback.id).where(contains(UserFeedback.message, search)),
            select(UserFeedback.id)
            .join(User, User.id == UserFeedback.user_id)
            .where(contains(User.name, search) | contains(User.email, search)),
        )
        listed = listed.where(UserFeedback.id.in_(matching))
    return listed


async def list_feedback(
    session: AsyncSession, *, search: str = "", offset: int, limit: int
) -> list[FeedbackEntry]:
    """One page of the messages matching ``search`` with their senders, unread
    first and newest first within each group."""
    result = await session.execute(
        _feedback_query(search)
        .order_by(
            UserFeedback.read_at.is_not(None), UserFeedback.created_at.desc(), UserFeedback.id
        )
        .offset(offset)
        .limit(limit)
    )
    return [FeedbackEntry(feedback, sender) for feedback, sender in result.tuples()]


async def count_matching_feedback(session: AsyncSession, search: str) -> int:
    """The number of messages matching ``search``."""
    return await count_rows(session, _feedback_query(search))


async def count_feedback(session: AsyncSession) -> tuple[int, int]:
    """The number of unread messages and of all messages."""
    unread, total = (
        await session.execute(
            select(
                func.count(UserFeedback.id).filter(UserFeedback.read_at.is_(None)),
                func.count(UserFeedback.id),
            )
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


async def delete_feedback(session: AsyncSession, feedback_id: UUID) -> bool:
    """Delete one message. False when no message has ``feedback_id``."""
    result = await session.execute(
        delete(UserFeedback).where(UserFeedback.id == feedback_id).returning(UserFeedback.id)
    )
    await session.commit()
    return result.scalar_one_or_none() is not None


def _sender_label(sender: User | None) -> str:
    if sender is None:
        return "Deleted user"
    return f"{sender.name} ({sender.email})"


def _render_feedback_card(
    entry: FeedbackEntry,
    on_toggle: Callable[[UUID, bool], Awaitable[None]],
    on_delete: Callable[[UUID], Awaitable[None]],
) -> None:
    feedback = entry.feedback
    unread = feedback.read_at is None
    with ui.card().classes("w-full gap-2" if unread else "w-full gap-2 opacity-70"):
        with ui.row().classes("w-full items-center gap-2"):
            if unread:
                ui.badge("New", color="primary")
            ui.label(_sender_label(entry.sender)).classes("font-medium")
            ui.label(feedback.created_at.strftime("%Y-%m-%d %H:%M")).classes(
                "text-sm text-gray-500"
            )
            ui.space()
            ui.button(
                "Mark as read" if unread else "Mark as unread",
                icon="mark_email_read" if unread else "mark_email_unread",
                on_click=partial(on_toggle, feedback.id, unread),
            ).props("flat dense no-caps")
            ui.button(
                "Delete", icon="delete", on_click=partial(_confirm_delete, feedback.id, on_delete)
            ).props("flat dense no-caps color=negative").mark(f"delete-feedback-{feedback.id}")
        ui.label(feedback.message).classes("w-full whitespace-pre-wrap break-words")


def _confirm_delete(feedback_id: UUID, on_delete: Callable[[UUID], Awaitable[None]]) -> None:
    async def confirmed() -> None:
        dialog.close()
        await on_delete(feedback_id)

    with ui.dialog() as dialog, ui.card().classes("w-96"):
        ui.label("Delete this message?").classes("text-lg font-bold")
        ui.label("It cannot be restored.").classes("text-sm text-gray-600")
        render_dialog_actions(
            on_confirm=confirmed,
            on_cancel=dialog.close,
            confirm_label="Delete message",
            confirm_props="color=negative",
        )
    dialog.open()


async def render_feedback_panel(
    page_user_id: str, on_unread: Callable[[int], None] | None = None
) -> None:
    """Render the feedback panel for the admin ``page_user_id``, whose marks
    it records. ``on_unread`` hears the unread count after every load."""
    search = ""
    with ui.column().classes("w-full gap-4"):
        ui.markdown("## Feedback")
        summary = ui.label().classes("text-sm text-gray-600")
        search_box = render_table_search(
            "Search feedback by message, sender name or email", on_search=lambda text: find(text)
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
                matching = await count_matching_feedback(session, search) if search else total
                last_page = page_count(matching, FEEDBACK_PAGE_SIZE)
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

    @in_page_client
    async def remove(feedback_id: UUID) -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                found = await delete_feedback(session, feedback_id)
        except Exception:
            logger.exception("Failed to delete feedback %s", feedback_id)
            ui.notify("Failed to delete the message. Please try again.", type="negative")
            return
        if found:
            ui.notify("Message deleted", type="positive")
        else:
            ui.notify("This message no longer exists", type="warning")
        await load()

    await load()
