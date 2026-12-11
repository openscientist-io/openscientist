"""The job page's queue card, why a queued job waits, refreshed while it does."""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from nicegui import ui

from openscientist.auth import is_current_user_admin
from openscientist.job.queue import QueueState, read_queue
from openscientist.job.types import JobStatus
from openscientist.settings import get_settings
from openscientist.webapp_components.components.notifications import (
    fetch_notification_settings,
)
from openscientist.webapp_components.components.queue import queue_explanation
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.utils import is_client_connected, session_checked_timer

logger = logging.getLogger(__name__)

QUEUE_REFRESH_SECONDS = 5.0


@dataclass(frozen=True)
class QueueCard:
    """What the card shows, compared across ticks so it redraws only on a change."""

    lines: tuple[str, ...]
    #: Whether the viewing owner gets push notifications, None for any other viewer.
    notifications_on: bool | None
    admin_lines: tuple[str, ...]


def admin_queue_lines(state: QueueState, job_id: str) -> tuple[str, ...]:
    """The owner's standing in the fair-share order and why each job ahead of
    this one goes first, for an admin answering a support question."""
    entry = state.entry(job_id)
    if entry is None:
        return ()
    ahead = state.entries[: state.entries.index(entry)]
    by_priority = sum(1 for job in ahead if job.is_priority and not entry.is_priority)
    by_hours = sum(
        1
        for job in ahead
        if job.is_priority == entry.is_priority and job.slot_seconds < entry.slot_seconds
    )
    by_age = len(ahead) - by_priority - by_hours
    role = "a priority user" if entry.is_priority else "not a priority user"
    reasons = (
        f"Ahead of it {by_priority} from priority users, {by_hours} from users with fewer "
        f"slot hours and {by_age} queued earlier by users with as many."
        if ahead
        else "No job is ahead of it."
    )
    return (
        f"Owner {entry.owner_email or 'none'}, {role}, held slots for "
        f"{entry.slot_seconds / 3600:.1f} h in the last {state.window_hours:g} h.",
        reasons,
        "The Queue tab of the Admin page lists every queued job.",
    )


async def queue_card(context: _JobDetailContext) -> QueueCard | None:
    """The card for a job waiting in the queue, or None once it is not."""
    if context.job_info.status is not JobStatus.QUEUED:
        return None
    state = await read_queue(context.job_manager.busy_job_ids())
    standing = state.standing(context.job_id)
    if standing is None:
        return None
    notifications_on: bool | None = None
    if context.is_owner and not get_settings().airgap.enabled:
        settings = await fetch_notification_settings(context.user_id)
        notifications_on = settings is not None and settings[0]
    return QueueCard(
        lines=tuple(queue_explanation(standing, context.show_costs)),
        notifications_on=notifications_on,
        admin_lines=admin_queue_lines(state, context.job_id) if is_current_user_admin() else (),
    )


def _render_queue_card(card: QueueCard, context: _JobDetailContext) -> None:
    with (
        ui.card().classes("w-full mb-4 border-l-4 border-blue-500 bg-blue-50").mark("queue-card"),
        ui.row().classes("items-start gap-3 no-wrap"),
    ):
        ui.icon("hourglass_top", color="blue", size="md")
        with ui.column().classes("gap-1"):
            ui.label("Waiting to start").classes("text-blue-900 font-bold")
            for line in card.lines:
                ui.label(line).classes("text-blue-800")
            if card.notifications_on:
                ui.label("You will get a push notification when it starts.").classes(
                    "text-blue-800"
                )
            elif card.notifications_on is False:
                with ui.row().classes("items-center gap-2"):
                    ui.label("Turn on push notifications to hear when it starts.").classes(
                        "text-blue-800"
                    )
                    ui.button(
                        "Notifications",
                        icon="notifications",
                        on_click=context.notifications_dialog.open,
                    ).props("flat dense color=primary")
            if card.admin_lines:
                ui.label("Admin view").classes("text-blue-900 font-bold mt-2")
                for line in card.admin_lines:
                    ui.label(line).classes("text-blue-800 text-sm")


async def render_queue_panel(context: _JobDetailContext) -> Callable[[], None]:
    """Render the queue card and return the function that starts keeping it
    current, which the page calls once nothing else awaits, since a timer sends
    the page. The timer stops once the job leaves the queue."""
    try:
        first = await queue_card(context)
    except Exception:
        logger.exception("Failed to read the queue for job %s", context.job_id)
        first = None
    shown: dict[str, QueueCard | None] = {"card": first}
    timers: list[ui.timer] = []

    @ui.refreshable
    def render() -> None:
        card = shown["card"]
        if card is not None:
            _render_queue_card(card, context)

    render()

    async def tick() -> None:
        try:
            card = await queue_card(context)
        except Exception:
            logger.warning("Failed to refresh the queue for job %s", context.job_id, exc_info=True)
            return
        if card is None:
            for timer in timers:
                timer.deactivate()
        if card == shown["card"] or not is_client_connected():
            return
        shown["card"] = card
        render.refresh()

    def start() -> None:
        if shown["card"] is not None:
            timers.append(session_checked_timer(QUEUE_REFRESH_SECONDS, tick, context.user_id))

    return start
