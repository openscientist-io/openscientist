"""The admin Updates tab: the running version, the offered release and the
update it starts, now or once no job would be cancelled."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from nicegui import ui
from packaging.version import Version

from openscientist.admin_settings import AdminSettingsValues, current_admin_settings
from openscientist.database.models import User
from openscientist.releases import Release, ReleaseCheckError, fetch_releases, newest_release
from openscientist.update_gate import StartedJobs, UpdateGate, count_started_jobs
from openscientist.update_handoff import HEARTBEAT_STALE_SECONDS, Phase, UpdateStatus
from openscientist.version import __version__, get_commit
from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.pages.settings_panel import save_admin_settings
from openscientist.webapp_components.utils.permissions import (
    AdminAccess,
    admin_access,
    admin_user_id,
)

logger = logging.getLogger(__name__)

RELEASE_CHECK_EVERY_SECONDS = 3600.0
UPDATER_INSTALL_COMMAND = "uv run openscientist updater --install"

_checked: tuple[float, list[Release]] | None = None

type _Refresh = Callable[..., Awaitable[None]]


async def _releases(force: bool) -> list[Release]:
    """GitHub's releases, read again on ``force`` or once the last read is an hour old."""
    global _checked
    if force or _checked is None or time.monotonic() - _checked[0] > RELEASE_CHECK_EVERY_SECONDS:
        _checked = (time.monotonic(), await fetch_releases())
    return _checked[1]


def _gate() -> UpdateGate:
    from openscientist.web_app import get_job_manager

    return get_job_manager().update_gate


def _when(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _jobs_text(jobs: StartedJobs) -> str:
    return f"{jobs.busy} running or writing a report, {jobs.awaiting_feedback} awaiting feedback"


async def _requesting_admin(access: AdminAccess) -> str | None:
    """The acting admin's email once their admin rights survive a recheck, else None."""
    user_id = await admin_user_id()
    if user_id is None:
        return None
    async with access.session() as session:
        user = await session.get(User, user_id)
    return user.email if user is not None else str(user_id)


async def render_updates_panel() -> None:
    """Render the Updates tab."""
    container = ui.column().classes("w-full gap-4")
    await _render(container, force_check=False)


async def _render(container: ui.column, *, force_check: bool) -> None:
    with container:
        access = await admin_access()
        if access is None:
            return
        try:
            settings = await current_admin_settings()
        except Exception as exc:
            logger.error("Failed to load admin settings: %s", exc, exc_info=True)
            render_alert_banner(
                title="Error",
                message="Failed to load settings. Check server logs.",
                severity="error",
            )
            return
        gate = _gate()

        async def refresh(force: bool = False) -> None:
            container.clear()
            await _render(container, force_check=force)

        with ui.card().classes("w-full p-6 gap-0"):
            ui.label("Updates").classes("text-lg font-bold mb-4")
            with _section("This server"):
                ui.label(f"Running OpenScientist {__version__} (commit {get_commit()}).").classes(
                    "text-sm text-gray-700"
                )
                updater_runs = _render_updater(gate)
                if gate.notice:
                    render_alert_banner(
                        title="The update did not start", message=gate.notice, severity="warning"
                    )
                _render_outcome(gate)
                pending = await _render_pending(gate, access, settings, refresh)
            ui.separator().classes("my-6")
            with _section("Releases"):
                if settings.airgapped:
                    render_alert_banner(
                        title="Updates need internet access",
                        message="Air-gap is on, so no release is checked or downloaded.",
                        severity="info",
                    )
                    return
                await _render_release(
                    access,
                    settings,
                    refresh,
                    force_check=force_check,
                    can_update=updater_runs and not pending,
                )
            ui.separator().classes("my-6")
            with _section("Waiting for quiet"):
                _render_feedback_wait(access, settings, refresh)


@contextmanager
def _section(title: str) -> Iterator[None]:
    """A titled block of the Updates card, headed like the groups of the Settings tab."""
    ui.label(title).classes("text-subtitle2 font-bold text-gray-700 mb-3")
    with ui.column().classes("w-full gap-4"):
        yield


def _render_updater(gate: UpdateGate) -> bool:
    """Show whether the host updater runs; whether it does."""
    heartbeat = gate.folder.read_heartbeat()
    stale = timedelta(seconds=HEARTBEAT_STALE_SECONDS)
    if heartbeat is not None and datetime.now(UTC) - heartbeat.beat_at <= stale:
        with ui.row().classes("items-center gap-2"):
            ui.icon("check_circle", color="positive")
            ui.label(
                f"The updater on the server is running (version {heartbeat.version})."
            ).classes("text-sm text-gray-700")
        return True
    render_alert_banner(
        title="No updater runs on the server",
        message=(
            "Someone with access to the server installs it once by running this command in "
            "the OpenScientist folder. Until then updates run from the terminal."
        ),
        severity="warning",
    )
    with ui.element("div").classes("w-full px-4 box-border"):
        ui.code(UPDATER_INSTALL_COMMAND, language="bash").classes("w-full")
    return False


def _render_outcome(gate: UpdateGate) -> None:
    status = gate.folder.read_status()
    request = gate.folder.read_request()
    if status is None or not status.finished:
        return
    if request is not None and request.id != status.request_id:
        return
    if status.phase is Phase.SUCCEEDED:
        render_alert_banner(
            title=f"Updated to {status.tag}",
            message=f"The update finished at {_when(status.updated_at)}.",
            severity="info",
        )
        return
    render_alert_banner(
        title=f"The update to {status.tag} failed",
        message=f"{status.message} The site runs the version it ran before.",
        severity="error",
        details=status.log_tail.splitlines() or None,
        expansion_title="Deploy log",
    )


_PHASE_TEXT = {
    Phase.STARTED: "The updater is checking the release.",
    Phase.DEPLOYING: "The updater is downloading and starting the release.",
}


def _progress(status: UpdateStatus | None, request_id: str) -> str:
    if status is None or status.request_id != request_id:
        return "Waiting for the updater to pick the request up."
    return _PHASE_TEXT.get(status.phase, "")


async def _render_pending(
    gate: UpdateGate, access: AdminAccess, settings: AdminSettingsValues, refresh: _Refresh
) -> bool:
    """Show a pending update; whether one is pending."""
    waiting = gate.folder.read_waiting()
    if waiting is not None:
        jobs = await count_started_jobs()

        async def cancel() -> None:
            if await admin_access() is None:
                return
            gate.cancel_wait()
            await _start_queued_jobs()
            ui.notify("The update no longer waits. Queued jobs start again.", type="info")
            await refresh()

        with ui.card().classes("w-full p-5 gap-4").props("data-testid=update-waiting"):
            ui.label(f"Waiting to update to {waiting.tag}").classes("font-bold")
            with ui.column().classes("gap-1 text-sm text-gray-700"):
                ui.label(f"Requested by {waiting.requested_by} at {_when(waiting.requested_at)}.")
                ui.label("No new job starts until the update has run.")
                ui.label(f"Jobs that would be cancelled: {_jobs_text(jobs)}.")
                ui.label(
                    "Jobs awaiting feedback stop holding the update after "
                    f"{settings.update_feedback_wait_hours:g} hours."
                )
            with ui.row().classes("gap-3"):
                _update_now_button(gate, access, waiting.tag, refresh, replacing_wait=True)
                ui.button("Cancel", icon="close", on_click=cancel).props("flat")
        return True

    request = gate.folder.read_request()
    status = gate.folder.read_status()
    if request is None or (
        status is not None and status.request_id == request.id and status.finished
    ):
        return False
    with ui.card().classes("w-full p-5 gap-4").props("data-testid=update-running"):
        ui.label(f"Updating to {request.tag}").classes("font-bold")
        with ui.column().classes("gap-1 text-sm text-gray-700"):
            ui.label(_progress(status, request.id))
            ui.label("The site goes down during the update and comes back on its own.")
        ui.button("Refresh", icon="refresh", on_click=lambda: refresh()).props("flat")
    return True


async def _start_queued_jobs() -> None:
    from openscientist.web_app import get_job_manager

    await asyncio.to_thread(get_job_manager().start_queued_jobs)


def _update_now_button(
    gate: UpdateGate, access: AdminAccess, tag: str, refresh: _Refresh, *, replacing_wait: bool
) -> None:
    async def confirm() -> None:
        jobs = await count_started_jobs()
        with ui.dialog() as dialog, ui.card():
            ui.label(f"Update to {tag} now?").classes("text-lg font-bold")
            if jobs.busy or jobs.awaiting_feedback:
                ui.label(
                    f"Updating now cancels {jobs.busy + jobs.awaiting_feedback} jobs "
                    f"({_jobs_text(jobs)})."
                ).classes("text-sm text-red-700")
            ui.label("The site goes down during the update and comes back on its own.").classes(
                "text-sm"
            )

            async def go() -> None:
                dialog.close()
                requester = await _requesting_admin(access)
                if requester is None:
                    return
                if replacing_wait:
                    gate.cancel_wait()
                if gate.update_now(tag, requester):
                    ui.notify(f"The update to {tag} has started.", type="positive")
                else:
                    ui.notify("Another update is already pending.", type="warning")
                await refresh()

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Update and restart", on_click=go).props("color=negative")
        dialog.open()

    ui.button("Update now", icon="system_update", on_click=confirm).props("color=primary")


async def _render_release(
    access: AdminAccess,
    settings: AdminSettingsValues,
    refresh: _Refresh,
    *,
    force_check: bool,
    can_update: bool,
) -> None:
    async def toggle_betas(event: object) -> None:
        value = bool(getattr(event, "value", False))
        success, message = await save_admin_settings(access, {"include_prereleases": value})
        if not success:
            ui.notify(message, type="negative")
        await refresh()

    with ui.row().classes("items-center gap-6"):
        ui.switch("Offer beta releases", value=settings.include_prereleases, on_change=toggle_betas)
        ui.button("Check for updates", icon="refresh", on_click=lambda: refresh(True)).props("flat")

    try:
        releases = await _releases(force_check)
    except ReleaseCheckError as exc:
        logger.warning("Release check failed: %s", exc)
        render_alert_banner(
            title="Could not check for updates", message=str(exc), severity="warning"
        )
        return

    newest = newest_release(
        releases, Version(__version__), include_prereleases=settings.include_prereleases
    )
    if newest is None:
        kind = "release, betas included" if settings.include_prereleases else "stable release"
        ui.label(f"OpenScientist {__version__} is the newest {kind}.").classes(
            "text-sm text-gray-700"
        )
        return

    gate = _gate()
    with ui.card().classes("w-full p-5 gap-4").props("data-testid=update-offer"):
        with ui.row().classes("items-center gap-3"):
            ui.label(f"OpenScientist {newest.tag} is available").classes("font-bold")
            if newest.prerelease:
                ui.badge("Beta", color="orange")
            if newest.url:
                ui.link("Release notes", newest.url, new_tab=True).classes("text-sm")
        if not can_update:
            return

        async def when_quiet() -> None:
            requester = await _requesting_admin(access)
            if requester is None:
                return
            if gate.update_when_quiet(newest.tag, requester):
                ui.notify(
                    f"The update to {newest.tag} runs once no job would be cancelled.",
                    type="positive",
                )
            else:
                ui.notify("Another update is already pending.", type="warning")
            await refresh()

        with ui.row().classes("gap-3"):
            _update_now_button(gate, access, newest.tag, refresh, replacing_wait=False)
            ui.button("Update when quiet", icon="schedule", on_click=when_quiet).props("outline")


def _render_feedback_wait(
    access: AdminAccess, settings: AdminSettingsValues, refresh: _Refresh
) -> None:
    with ui.row().classes("items-end gap-4"):
        hours = ui.number(
            "Feedback wait before an update",
            value=settings.update_feedback_wait_hours,
            min=0,
            suffix="hours",
        ).classes("w-72")

        async def save() -> None:
            if hours.value is None or float(hours.value) <= 0:
                ui.notify("Enter a number of hours above 0.", type="negative")
                return
            success, message = await save_admin_settings(
                access, {"update_feedback_wait_hours": float(hours.value)}
            )
            ui.notify(message, type="positive" if success else "negative")
            if success:
                await refresh()

        ui.button("Save", icon="save", on_click=save).props("flat")
    ui.label(
        "An update waiting for quiet stops waiting on jobs awaiting feedback after these hours, "
        "and the update cancels them."
    ).classes("text-xs text-gray-500 -mt-2")
