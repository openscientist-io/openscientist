"""Admin panel with the feedback users send and whether an admin has read it."""

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import UUID

from nicegui import ui
from sqlalchemy import ColumnElement, Select, String, delete, func, select, true, union, update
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
from openscientist.webapp_components.components.common import (
    counted,
    format_relative_time,
    render_search_actions,
)
from openscientist.webapp_components.components.dialogs import open_confirm_dialog
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    TickedAction,
    shown_from,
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


def _ticked(feedback_ids: Collection[str]) -> ColumnElement[bool]:
    """The messages among ``feedback_ids``, which the browser names."""
    return UserFeedback.id.expression.cast(String).in_(feedback_ids)


def _feedback_query(search: str, ticked: Collection[str] = ()) -> Select[tuple[UserFeedback, User]]:
    """The ``ticked`` messages, or without any those listed for ``search``,
    with their senders, unread first and newest first within each group."""
    return (
        select(UserFeedback, User)
        .outerjoin(User, User.id == UserFeedback.user_id)
        .where(_ticked(ticked) if ticked else _listed(search))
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
    session: AsyncSession, chosen: ColumnElement[bool], *, read: bool, admin_id: UUID
) -> int:
    """Mark the ``chosen`` messages read by ``admin_id``, or unread again,
    returning how many were not so already."""
    result = await session.execute(
        update(UserFeedback)
        .where(chosen, UserFeedback.read_at.is_(None) == read)
        .values(read_at=func.now() if read else None, read_by=admin_id if read else None)
        .returning(UserFeedback.id)
    )
    await session.commit()
    return len(result.all())


async def delete_feedback(session: AsyncSession, feedback_ids: Collection[UUID]) -> int:
    """Delete the messages among ``feedback_ids``, returning how many still
    existed."""
    result = await session.execute(
        delete(UserFeedback).where(UserFeedback.id.in_(feedback_ids)).returning(UserFeedback.id)
    )
    await session.commit()
    return len(result.all())


async def feedback_csv(session: AsyncSession, search: str, ticked: Collection[str] = ()) -> str:
    """The ``ticked`` messages, or without any every one listed for
    ``search``, as CSV in the panel's order, with the email of the admin who
    read each and its sender's account, blank once the account is deleted."""
    rows = list((await session.execute(_feedback_query(search, ticked))).tuples())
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


def _sender_label(sender: User | None) -> str:
    if sender is None:
        return "Deleted user"
    return f"{sender.name} ({sender.email})"


def _feedback_row(entry: FeedbackEntry) -> dict[str, Any]:
    """One message of the feedback table, as its slots read it."""
    feedback = entry.feedback
    sender = entry.sender
    status = None if sender is None else approval_status(sender)
    sent = f"{feedback.created_at:%Y-%m-%d %H:%M}"
    return {
        "id": str(feedback.id),
        "tick_name": f"the message {_sender_label(sender)} sent {sent}",
        "unread": feedback.read_at is None,
        "sender": _sender_label(sender),
        "status": status,
        "status_color": None if status is None else _STATUS_COLORS[status],
        "joined": None if sender is None else f"Joined {format_relative_time(sender.created_at)}",
        "joined_on": None if sender is None else sender.created_at.strftime("%Y-%m-%d"),
        "jobs": None
        if sender is None
        else ("1 job" if entry.sender_jobs == 1 else f"{entry.sender_jobs} jobs"),
        "sent": f"Sent {sent}",
        "message": feedback.message,
    }


_FEEDBACK_COLUMNS: list[dict[str, Any]] = [
    {
        "name": "sender",
        "label": "Sender",
        "field": "sender",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {
        "name": "message",
        "label": "Message",
        "field": "message",
        "align": "left",
        **shown_from("tablet", wraps=True),
    },
]

_SENDER_SLOT = r"""
<q-td :props="props" class="align-top" :class="{ 'opacity-70': !props.row.unread }">
  <div class="row items-center q-gutter-x-sm">
    <q-badge v-if="props.row.unread" color="primary" label="New" />
    <span class="text-weight-medium">{{ props.value }}</span>
    <q-badge v-if="props.row.status" :color="props.row.status_color" :label="props.row.status" />
  </div>
  <div v-if="props.row.joined" class="text-xs text-grey-7">
    <span>{{ props.row.joined }}<q-tooltip>{{ props.row.joined_on }}</q-tooltip></span>
    <span class="q-ml-sm">{{ props.row.jobs }}</span>
  </div>
  <div class="text-xs text-grey-7">{{ props.row.sent }}</div>
  <div class="md:hidden whitespace-pre-wrap mt-2">{{ props.row.message }}</div>
</q-td>
"""

_MESSAGE_SLOT = r"""
<q-td :props="props" class="align-top" :class="{ 'opacity-70': !props.row.unread }">
  <div class="whitespace-pre-wrap wrap-anywhere min-w-64">{{ props.value }}</div>
</q-td>
"""


async def render_feedback_panel(
    page_user_id: str, on_unread: Callable[[int], None] | None = None
) -> None:
    """Render the feedback panel for the admin ``page_user_id``, whose marks
    it records, with buttons beside the search box acting on the ticked
    messages. With none ticked, marking read and downloading take every message
    listed. ``on_unread`` hears the unread count after every load."""
    with ui.column().classes("w-full gap-4"):
        summary = ui.label().classes("text-sm text-gray-600")
        with render_search_actions() as actions:
            ticked_actions = [
                TickedAction(
                    "delete-feedback",
                    "delete",
                    "negative",
                    "Delete the ticked messages",
                    lambda ticked: confirm_delete(ticked),
                ),
                TickedAction(
                    "mark-read",
                    "mark_email_read",
                    "primary",
                    "Mark the ticked messages, or every message listed, as read",
                    lambda ticked: mark(ticked, True),
                    applies=lambda row: bool(row["unread"]),
                    always_enabled=True,
                ),
                TickedAction(
                    "mark-unread",
                    "mark_email_unread",
                    "primary",
                    "Mark the ticked messages as unread",
                    lambda ticked: mark(ticked, False),
                    applies=lambda row: not row["unread"],
                ),
                TickedAction(
                    "export-feedback",
                    "download",
                    "primary",
                    "Download the ticked messages, or every message listed, "
                    "with their senders as CSV",
                    lambda ticked: export(ticked),
                    always_enabled=True,
                ),
            ]

        async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
            access = await admin_access()
            if access is None:
                return None
            async with access.session() as session:
                unread, total = await count_feedback(session)
                listed = (await count_feedback(session, search))[1] if search else total
                entries = await list_feedback(session, search=search, offset=offset, limit=limit)
            summary.set_text(f"{unread} unread of {total}")
            if on_unread is not None:
                on_unread(unread)
            return TablePage([_feedback_row(entry) for entry in entries], listed, total)

        def setup(table: ui.table) -> None:
            # Keeps the tick box of a long message beside its first line.
            table.classes("[&_td.q-table--col-auto-width]:align-top")
            table.add_slot("body-cell-sender", _SENDER_SLOT)
            table.add_slot("body-cell-message", _MESSAGE_SLOT)

        feedback = PagedTable(
            load_page,
            columns=_FEEDBACK_COLUMNS,
            row_key="id",
            search_placeholder="Search feedback by message, sender name or email",
            empty="No feedback yet.",
            error_message="Failed to load feedback. Check server logs.",
            marker="feedback-list",
            setup=setup,
            dense=True,
            selection="multiple",
            row_name="tick_name",
            ticked_actions=ticked_actions,
            beside_search=actions,
        )

    async def changed() -> None:
        feedback.clear_selection()
        await feedback.reload()

    @in_page_client
    async def mark(ticked: list[str], read: bool) -> None:
        access = await admin_access()
        if access is None:
            return
        state = "read" if read else "unread"
        chosen = _ticked(ticked) if ticked else _listed(feedback.search_text)
        try:
            async with access.session() as session:
                marked = await set_feedback_read(
                    session, chosen, read=read, admin_id=UUID(page_user_id)
                )
        except Exception:
            logger.exception("Failed to mark feedback %s", state)
            ui.notify(f"Failed to mark the messages {state}. Please try again.", type="negative")
            return
        if marked:
            ui.notify(f"Marked {counted(marked, 'message')} as {state}", type="positive")
        else:
            ui.notify(f"No message left to mark as {state}", type="info")
        await changed()

    @in_page_client
    async def remove(feedback_ids: list[UUID]) -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                deleted = await delete_feedback(session, feedback_ids)
        except Exception:
            logger.exception("Failed to delete feedback %s", feedback_ids)
            ui.notify("Failed to delete the messages. Please try again.", type="negative")
            return
        if deleted:
            ui.notify(f"Deleted {counted(deleted, 'message')}", type="positive")
        else:
            ui.notify("No ticked message is left to delete", type="info")
        await changed()

    async def confirm_delete(ticked: list[str]) -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                found = await session.execute(
                    select(UserFeedback.id, UserFeedback.message)
                    .where(_ticked(ticked))
                    .order_by(UserFeedback.created_at.desc(), UserFeedback.id)
                )
                messages = dict(found.tuples().all())
        except Exception:
            logger.exception("Failed to list feedback to delete")
            ui.notify("Failed to load the messages. Please try again.", type="negative")
            return
        if not messages:
            await changed()
            return
        one = len(messages) == 1
        count = counted(len(messages), "message")
        open_confirm_dialog(
            title="Delete message" if one else "Delete messages",
            question="Delete this message?" if one else f"Delete these {count}?",
            items=list(messages.values()),
            detail="It cannot be restored." if one else "They cannot be restored.",
            confirm_label=f"Delete {count}",
            run=partial(remove, list(messages)),
        )

    async def export(ticked: list[str]) -> None:
        access = await admin_access()
        if access is None:
            return
        try:
            async with access.session() as session:
                text = await feedback_csv(session, feedback.search_text, ticked)
        except Exception:
            logger.exception("Failed to export feedback")
            ui.notify("Failed to export the messages. Check server logs.", type="negative")
            return
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        # The byte order mark makes spreadsheets read the names as UTF-8.
        ui.download.content(
            text.encode("utf-8-sig"), f"openscientist-feedback-{day}.csv", "text/csv"
        )

    await feedback.reload()
