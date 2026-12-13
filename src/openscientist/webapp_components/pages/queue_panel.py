"""The admin Queue tab, every queued job in the order the scheduler starts them."""

from __future__ import annotations

import logging

from nicegui import ui

from openscientist.job.queue import QueueState, read_queue
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.utils import session_checked_timer
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 5.0

_COLUMNS = [
    {"name": "position", "label": "Place", "field": "position", "align": "right"},
    {"name": "job_id", "label": "Job ID", "field": "job_id", "align": "left"},
    {"name": "owner", "label": "Owner", "field": "owner", "align": "left"},
    {"name": "priority", "label": "Priority user", "field": "priority", "align": "center"},
    {"name": "slot_hours", "label": "Slot hours", "field": "slot_hours", "align": "right"},
    {"name": "queued", "label": "Queued since", "field": "queued", "align": "left"},
    {"name": "waits_on", "label": "Waits on", "field": "waits_on", "align": "left"},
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


async def render_queue_panel(page_user_id: str) -> None:
    """Render the Queue tab. Every tick rechecks the caller's admin rights, and
    the first tick without them stops the timer."""
    if await admin_access() is None:
        return
    caption = ui.label().classes("text-sm text-gray-600")
    failure = ui.column().classes("w-full")
    table = ui.table(columns=_COLUMNS, rows=[], row_key="job_id").classes("w-full")
    table.mark("admin-queue-table")
    empty = ui.label("No job is waiting.").classes("text-gray-500")

    def show(state: QueueState | None) -> None:
        failure.clear()
        if state is None:
            with failure:
                render_alert_banner(
                    title="Error",
                    message="The queue could not be read. Check server logs.",
                    severity="error",
                )
            return
        caption.set_text(queue_caption(state))
        rows = queue_rows(state)
        if rows != table.rows:
            table.rows = rows
            table.update()
        table.set_visibility(bool(rows))
        empty.set_visibility(not rows)

    show(await _read())

    async def guarded_refresh() -> None:
        if await admin_access() is None:
            timer.deactivate()
            return
        show(await _read())

    timer = session_checked_timer(REFRESH_SECONDS, guarded_refresh, page_user_id)
