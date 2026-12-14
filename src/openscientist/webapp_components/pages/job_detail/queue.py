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
from openscientist.webapp_components.components.queue import (
    FAIR_SHARE_NOTE,
    jobs_ahead,
    queue_hold,
)
from openscientist.webapp_components.pages.job_detail.common import _JobDetailContext
from openscientist.webapp_components.utils import is_client_connected, session_checked_timer

logger = logging.getLogger(__name__)

QUEUE_REFRESH_SECONDS = 5.0


@dataclass(frozen=True)
class AdminStanding:
    """The owner's standing in the fair-share order and why each job ahead of
    this one goes first, for an admin answering a support question."""

    owner_email: str | None
    is_priority: bool
    slot_hours: float
    window_hours: float
    ahead_by_priority: int
    ahead_by_hours: int
    ahead_by_age: int


@dataclass(frozen=True)
class QueueCard:
    """What the card shows, compared across ticks so it redraws only on a change."""

    hold: str
    #: The rounded count of jobs ahead and its caption.
    place: tuple[str, str]
    busy: int
    slots: int
    wait: str | None
    #: Whether the viewing owner gets push notifications, None for any other viewer.
    notifications_on: bool | None
    admin: AdminStanding | None


def admin_standing(state: QueueState, position: int) -> AdminStanding:
    """The standing of the job at 1-based ``position`` in the queue."""
    entry = state.entries[position - 1]
    ahead = state.entries[: position - 1]
    by_priority = sum(1 for job in ahead if job.is_priority and not entry.is_priority)
    by_hours = sum(
        1
        for job in ahead
        if job.is_priority == entry.is_priority and job.slot_seconds < entry.slot_seconds
    )
    return AdminStanding(
        owner_email=entry.owner_email,
        is_priority=entry.is_priority,
        slot_hours=entry.slot_seconds / 3600,
        window_hours=state.window_hours,
        ahead_by_priority=by_priority,
        ahead_by_hours=by_hours,
        ahead_by_age=len(ahead) - by_priority - by_hours,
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
        hold=queue_hold(standing, context.show_costs),
        place=jobs_ahead(standing.position),
        busy=standing.busy,
        slots=standing.slots,
        wait=None if standing.wait is None else standing.wait.figure,
        notifications_on=notifications_on,
        admin=admin_standing(state, standing.position) if is_current_user_admin() else None,
    )


def _tiles(*tiles: tuple[str, str, str]) -> None:
    """Icon, figure and caption tiles sharing the card's width, two to a row
    on a phone once there are more than three."""
    phone_columns = len(tiles) if len(tiles) <= 3 else 2
    with ui.element("div").classes(
        f"w-full grid gap-2 sm:gap-3 grid-cols-{phone_columns} sm:grid-cols-{len(tiles)}"
    ):
        for icon, value, caption in tiles:
            with ui.element("div").classes(
                "flex flex-col sm:flex-row sm:items-center gap-1 sm:gap-3 "
                "px-2 sm:px-4 py-2 rounded-lg bg-white border border-blue-100"
            ):
                ui.icon(icon).classes("text-blue-500 text-xl sm:text-3xl")
                with ui.column().classes("gap-0"):
                    ui.label(value).classes(
                        "text-base sm:text-2xl font-semibold text-blue-900 leading-tight "
                        "whitespace-nowrap"
                    )
                    ui.label(caption).classes("text-xs text-blue-700")


def _note(icon: str, text: str) -> None:
    with ui.row().classes("items-center gap-2 no-wrap"):
        ui.icon(icon).classes("text-blue-500 text-lg")
        ui.label(text).classes("text-blue-800 text-sm")


def _render_admin_standing(admin: AdminStanding) -> None:
    ui.separator().classes("bg-blue-200")
    role = "a priority user" if admin.is_priority else "not a priority user"
    with ui.row().classes("items-center gap-2"):
        ui.icon("admin_panel_settings").classes("text-blue-500 text-xl")
        ui.label("Admin view").classes("text-blue-900 font-bold")
        ui.label(f"Owner {admin.owner_email or 'none'}, {role}.").classes("text-blue-800")
    _tiles(
        (
            "history",
            f"{admin.slot_hours:.1f} h",
            f"owner's slot time, last {admin.window_hours:g} h",
        ),
        ("star", str(admin.ahead_by_priority), "ahead from priority users"),
        ("timelapse", str(admin.ahead_by_hours), "ahead with fewer slot hours"),
        ("update", str(admin.ahead_by_age), "ahead by queuing earlier"),
    )
    _note("table_rows", "The Queue tab of the Admin page lists every queued job.")


def _render_queue_card(card: QueueCard, context: _JobDetailContext) -> None:
    with (
        ui.card()
        .classes("w-full mb-4 border-l-4 border-blue-500 bg-blue-50 gap-3")
        .mark("queue-card")
    ):
        with ui.row().classes("w-full items-center justify-between gap-3"):
            with ui.row().classes("items-center gap-3 no-wrap min-w-0"):
                ui.icon("hourglass_top", color="blue", size="md")
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label("Waiting to start").classes("text-blue-900 font-bold text-lg")
                    ui.label(card.hold).classes("text-blue-800")
            if card.notifications_on:
                with ui.row().classes("items-center gap-1 no-wrap"):
                    ui.icon("notifications_active", color="blue")
                    ui.label("Push notification when it starts").classes("text-blue-800")
            elif card.notifications_on is False:
                ui.button(
                    "Notify me when it starts",
                    icon="notifications",
                    on_click=context.notifications_dialog.open,
                ).props("outline dense color=primary")
        place = ("format_list_numbered", *card.place)
        slots = ("dns", f"{card.busy} of {card.slots}", "slots busy")
        if card.wait is None:
            _tiles(place, slots)
        else:
            _tiles(place, slots, ("schedule", card.wait, "rough wait, from recent runs"))
        _note("balance", FAIR_SHARE_NOTE)
        if card.admin is not None:
            _render_admin_standing(card.admin)


async def render_queue_panel(context: _JobDetailContext) -> Callable[[], None]:
    """Render the queue card and return the function that starts keeping it
    current, which the page calls once nothing else awaits, since a timer sends
    the page. The timer stops once the job leaves the queue."""
    try:
        first = await queue_card(context)
    except Exception:
        logger.exception("Failed to read the queue for job %s", context.job_id)
        first = None
    if first is None:
        return lambda: None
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
        await render.refresh()

    def start() -> None:
        timers.append(session_checked_timer(QUEUE_REFRESH_SECONDS, tick, context.user_id))

    return start
