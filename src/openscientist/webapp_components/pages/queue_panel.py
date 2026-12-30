"""The admin Queue tab, every queued job in the order the scheduler starts them."""

from __future__ import annotations

import logging

from nicegui import ui

from openscientist.job.queue import QueueState, read_queue
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    list_page,
    shown_from,
)
from openscientist.webapp_components.utils import session_checked_timer
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 5.0

_COLUMNS = [
    {
        "name": "position",
        "label": "Place",
        "field": "position",
        "align": "right",
        **shown_from("tablet"),
    },
    {
        "name": "job_id",
        "label": "Job ID",
        "field": "job_id",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {
        "name": "owner",
        "label": "Owner",
        "field": "owner",
        "align": "left",
        **shown_from("tablet", wraps=True),
    },
    {
        "name": "priority",
        "label": "Priority user",
        "field": "priority",
        "align": "center",
        **shown_from("laptop"),
    },
    {
        "name": "slot_hours",
        "label": "Slot hours",
        "field": "slot_hours",
        "align": "right",
        **shown_from("desktop"),
    },
    {
        "name": "queued",
        "label": "Queued since",
        "field": "queued",
        "align": "left",
        **shown_from("laptop"),
    },
    {
        "name": "waits_on",
        "label": "Waits on",
        "field": "waits_on",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
]


def queue_caption(state: QueueState) -> str:
    return (
        f"{state.busy} of {state.slots} slots busy, {len(state.entries)} jobs queued. "
        f"Priority users go first, then users with fewer slot hours in the last "
        f"{state.window_hours:g} h, then the job queued first."
    )


def queue_rows(state: QueueState) -> list[dict[str, object]]:
    """One row per queued job, in the order the scheduler starts them."""
    slot_wait = "a free slot" if state.busy >= state.slots else "the next pick"
    return [
        {
            "position": position,
            "job_id": entry.job_id,
            "owner": entry.owner_email or "none",
            "priority": "yes" if entry.is_priority else "no",
            "slot_hours": f"{entry.slot_seconds / 3600:.1f}",
            "queued": entry.created_at.strftime("%Y-%m-%d %H:%M UTC"),
            "waits_on": entry.queue_reason or state.held_by or slot_wait,
        }
        for position, entry in enumerate(state.entries, start=1)
    ]


async def _read() -> QueueState | None:
    from openscientist import web_app

    try:
        return await read_queue(web_app.get_job_manager().busy_job_ids())
    except Exception:
        logger.exception("Failed to read the queue for the Queue tab")
        return None


def _matching(rows: list[dict[str, object]], search: str) -> list[dict[str, object]]:
    """The ``rows`` whose job ID, owner or wait holds ``search``, ignoring case."""
    wanted = search.casefold()
    return [
        row
        for row in rows
        if any(wanted in str(row[field]).casefold() for field in ("job_id", "owner", "waits_on"))
    ]


async def render_queue_panel(page_user_id: str) -> None:
    """Render the Queue tab. Every tick rechecks the caller's admin rights, and
    the first tick without them stops the timer."""
    if await admin_access() is None:
        return
    caption = ui.label().classes("text-sm text-gray-600")
    failure = ui.column().classes("w-full")
    rows: list[dict[str, object]] = []

    async def load_page(search: str, offset: int, limit: int) -> TablePage:
        return list_page(_matching(rows, search) if search else rows, offset, limit)

    table = PagedTable(
        load_page,
        columns=_COLUMNS,
        row_key="job_id",
        search_placeholder="Search queued jobs by ID, owner or wait",
        empty="No job is waiting.",
        error_message="The queue could not be shown. Check server logs.",
        marker="admin-queue-table",
    )

    def show(state: QueueState | None) -> bool:
        """Show ``state``, telling whether its rows changed."""
        nonlocal rows
        failure.clear()
        if state is None:
            with failure:
                render_alert_banner(
                    title="Error",
                    message="The queue could not be read. Check server logs.",
                    severity="error",
                )
            return False
        caption.set_text(queue_caption(state))
        latest = queue_rows(state)
        if latest == rows:
            return False
        rows = latest
        return True

    show(await _read())
    await table.reload()

    async def guarded_refresh() -> None:
        if await admin_access() is None:
            timer.deactivate()
            return
        if show(await _read()):
            await table.reload()

    timer = session_checked_timer(REFRESH_SECONDS, guarded_refresh, page_user_id)
