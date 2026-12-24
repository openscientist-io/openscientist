"""Feedback panel for jobs awaiting user input."""

from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID

from nicegui import ui

from openscientist.database.session import thread_safe_user_session
from openscientist.job.types import JobInfo, JobStatus
from openscientist.knowledge_state import KnowledgeState
from openscientist.orchestrator.iteration import FEEDBACK_TIMEOUT_SECONDS, update_job_status
from openscientist.webapp_components.utils import (
    guard_client,
    in_page_client,
)
from openscientist.webapp_components.utils.permissions import current_job_access


async def _submit_feedback_and_continue(
    job_dir: Path, job_id: str, user_id: str, completed_iter: int, feedback_text: str
) -> bool:
    """Save the feedback and resume the job, returning whether the job moved
    to running. A failed feedback save is raised."""
    access = await current_job_access(job_id, user_id)
    if access is None:
        ui.notify("You no longer have access to this job.", type="negative")
        return False
    if not access.can_edit:
        ui.notify("You no longer have edit access to this job.", type="negative")
        return False

    as_user = partial(thread_safe_user_session, UUID(user_id))
    async with as_user() as session:
        ks = await KnowledgeState.load_from_database(job_id, session)
        if feedback_text.strip():
            ks.add_feedback(feedback_text.strip(), completed_iter)
            await ks.save_to_database(job_id, session)

    try:
        resumed = await update_job_status(
            job_dir,
            "running",
            allowed_from=("awaiting_feedback",),
            open_session=as_user,
            retry_for=0,
        )
    except Exception:
        ui.notify("Failed to continue job. Please try again.", type="negative")
        return False
    if not resumed:
        ui.notify("This job is no longer waiting for feedback.", type="warning")
        ui.navigate.to(f"/job/{job_id}")
        return False
    ui.notify("Continuing to next iteration", type="positive")
    ui.navigate.to(f"/job/{job_id}")
    return True


def _parse_awaiting_started_at(awaiting_since: str | None) -> datetime | None:
    if not awaiting_since:
        return None
    try:
        started = datetime.fromisoformat(awaiting_since)
    except (ValueError, TypeError):
        return None
    if started.tzinfo is None:
        return started.replace(tzinfo=UTC)
    return started


def _render_feedback_countdown(awaiting_since: str | None) -> None:
    started = _parse_awaiting_started_at(awaiting_since)
    if started is None:
        ui.label("Auto-continues after 15 minutes if no response.").classes(
            "text-xs text-gray-500 mt-2"
        )
        return

    countdown_label = ui.label("").classes("text-xs text-gray-500 mt-2")
    timer_ref: list[ui.timer | None] = [None]

    @guard_client
    def update_countdown() -> None:
        now = datetime.now(UTC)
        elapsed = (now - started).total_seconds()
        remaining = FEEDBACK_TIMEOUT_SECONDS - elapsed
        if remaining <= 0:
            countdown_label.text = "Auto-continuing now..."
            if timer_ref[0]:
                timer_ref[0].deactivate()
            return
        mins = int(remaining // 60)
        secs = int(remaining % 60)
        countdown_label.text = f"Auto-continues in {mins}:{secs:02d} if no response."

    update_countdown()
    timer_ref[0] = ui.timer(1.0, update_countdown)


def _render_feedback_panel(
    latest_job: JobInfo,
    can_edit: bool,
    job_dir: Path,
    job_id: str,
    user_id: str,
) -> None:
    if latest_job.status != JobStatus.AWAITING_FEEDBACK or latest_job.stop_request:
        return

    completed_iter = max(1, latest_job.iterations_completed)
    awaiting_since = latest_job.started_at

    with ui.card().classes("w-full mt-2 bg-yellow-50 border-2 border-yellow-400 p-6"):
        prompt = "Awaiting Your Input" if can_edit else "Awaiting Feedback"
        ui.label(f"Iteration {completed_iter} Complete - {prompt}").classes(
            "text-h6 font-bold text-yellow-800"
        )
        if can_edit:
            ui.label(
                "Provide guidance for the next iteration, or continue without feedback."
            ).classes("text-sm text-gray-700 mb-4")
            feedback_input = ui.textarea(
                label="Your Feedback (optional)",
                placeholder="e.g., Focus on metabolic pathways, or investigate the correlation with gene X...",
            ).classes("w-full")

            @in_page_client
            async def submit_feedback(
                fi: ui.textarea = feedback_input, ci: int = completed_iter
            ) -> None:
                if not submit_button.enabled:
                    return
                submit_button.disable()
                continue_button.disable()
                resumed = False
                try:
                    resumed = await _submit_feedback_and_continue(
                        job_dir, job_id, user_id, ci, fi.value
                    )
                finally:
                    if (
                        not resumed
                        and not submit_button.is_deleted
                        and not continue_button.is_deleted
                    ):
                        submit_button.enable()
                        continue_button.enable()

            with ui.row().classes("w-full gap-2 mt-2"):
                submit_button = ui.button(
                    "Submit & Continue",
                    on_click=submit_feedback,
                    icon="send",
                ).props("color=primary")
                continue_button = ui.button(
                    "Continue Without Feedback",
                    on_click=submit_feedback,
                    icon="arrow_forward",
                ).props("color=secondary outline")
        else:
            ui.label("You have view-only access to this job.").classes(
                "text-sm text-gray-500 italic mb-4"
            )
            _render_feedback_countdown(awaiting_since)
