"""New job submission page."""

import logging
import uuid
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, Self

from nicegui import app, ui
from nicegui.events import GenericEventArguments, UploadEventArguments

from openscientist.admin_settings import costs_visible, current_admin_settings, hide_cost_amounts
from openscientist.auth import (
    can_current_user_start_jobs,
    get_current_user_id,
    is_current_user_admin,
    require_auth,
)
from openscientist.exceptions import BudgetExceededError, IterationLimitError
from openscientist.osai.launch import LaunchError, start_planning
from openscientist.providers import check_provider_config
from openscientist.upload_limits import MAX_UPLOAD_FILES_PER_REQUEST
from openscientist.webapp_components.components.banners import (
    render_config_error_banner,
    render_pending_approval_notice,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.utils.permissions import revalidate_session
from openscientist.webapp_components.utils.session import (
    PendingUpload,
    begin_upload,
    clear_upload_storage,
    clear_uploaded_files,
    finish_upload,
    get_uploaded_files,
    remove_uploaded_files,
    save_uploaded_file,
)

logger = logging.getLogger(__name__)

#: The two ways to start work from the page.
_DISCOVERY = "discovery"
_OSAI = "osai"

app.on_startup(clear_upload_storage)
app.on_shutdown(clear_upload_storage)


def _build_upload_session_id(user_id: str | None, client: object) -> str:
    """Build an upload-session key scoped to user and websocket client."""
    effective_user_id = user_id or "anonymous"
    client_id = str(getattr(client, "id", id(client)))
    return f"{effective_user_id}:{client_id}"


def _persist_uploaded_files(session_id: str) -> list[Path]:
    """Return temp file paths for all uploaded files in the session."""
    return [uploaded_file["path"] for uploaded_file in get_uploaded_files(session_id)]


def _notify_creation_error(error: Exception) -> None:
    """Show user-friendly notification for job creation failures."""
    error_msg = str(error).lower()
    if "authentication" in error_msg or "api key" in error_msg:
        ui.notify(
            "Authentication error. Please contact your administrator to check API credentials.",
            type="negative",
        )
        return
    if "event loop" in error_msg:
        ui.notify("Internal server error. Please try again or contact support.", type="negative")
        return
    ui.notify("Error creating job. Please try again or contact support.", type="negative")


async def _submit_job(
    *,
    job_manager: Any,
    session_id: str,
    research_question: ui.textarea,
    max_iterations: ui.number,
    use_hypotheses: ui.switch,
    coinvestigate_mode: ui.switch,
) -> None:
    """Validate input and create a new discovery job."""
    user_info = await revalidate_session()
    if user_info is None:
        ui.notify("Authentication required. Please log in again.", type="negative")
        ui.navigate.to("/login")
        return
    if not user_info["can_start_jobs"]:
        ui.notify("Your account is pending administrator approval.", type="warning")
        return

    question = research_question.value.strip()
    if not question:
        ui.notify("Please enter a research question", type="negative")
        return

    current_user_id = user_info["user_id"]

    job_id = str(uuid.uuid4())
    data_files = _persist_uploaded_files(session_id)
    mode = "coinvestigate" if coinvestigate_mode.value else "autonomous"

    try:
        await job_manager.create_job(
            job_id=job_id,
            research_question=question,
            data_files=data_files,
            max_iterations=int(max_iterations.value),
            use_hypotheses=use_hypotheses.value,
            auto_start=True,
            investigation_mode=mode,
            owner_id=current_user_id,
        )
        ui.notify(f"Job {job_id} created and started!", type="positive")
        clear_uploaded_files(session_id)
        ui.navigate.to(f"/job/{job_id}")
    except (BudgetExceededError, IterationLimitError) as exc:
        logger.warning("Job creation refused by an admin limit: %s", exc)
        message = str(exc)
        if not await costs_visible(is_current_user_admin()):
            message = hide_cost_amounts(message) or message
        ui.notify(message, type="negative")
    except Exception as exc:
        logger.error("Error creating job: %s", exc, exc_info=True)
        _notify_creation_error(exc)


async def _start_osai(*, job_manager: Any, session_id: str, goal: ui.textarea) -> None:
    """Validate the goal and start a plan job, in which OSAI turns the goal
    into a research plan."""
    user_info = await revalidate_session()
    if user_info is None:
        ui.notify("Authentication required. Please log in again.", type="negative")
        ui.navigate.to("/login")
        return
    if not user_info["can_start_jobs"]:
        ui.notify("Your account is pending administrator approval.", type="warning")
        return
    text = goal.value.strip()
    if len(text) < 10:
        ui.notify("Describe your goal in at least 10 characters", type="negative")
        return
    try:
        job = await start_planning(
            job_manager,
            user_id=uuid.UUID(user_info["user_id"]),
            goal=text,
            data_files=_persist_uploaded_files(session_id),
        )
    except LaunchError as exc:
        logger.warning("The plan job was not started: %s", exc)
        message = str(exc)
        if not await costs_visible(is_current_user_admin()):
            message = hide_cost_amounts(message) or message
        ui.notify(message, type="negative")
        return
    except Exception as exc:
        logger.error("Error starting OSAI: %s", exc, exc_info=True)
        _notify_creation_error(exc)
        return
    ui.notify("OSAI started", type="positive")
    clear_uploaded_files(session_id)
    ui.navigate.to(f"/job/{job.job_id}")


def _handle_upload(e: UploadEventArguments, session_id: str) -> Awaitable[None]:
    """Claim the filename before scheduling its upload handler."""
    return _save_upload(e, session_id, begin_upload(session_id, e.file))


async def _save_upload(e: UploadEventArguments, session_id: str, upload: PendingUpload) -> None:
    """Save a live upload within the page's limits."""
    try:
        name = e.file.name
        admin = await current_admin_settings()
        if e.file.size() > admin.max_file_size_mb * 1024 * 1024:
            ui.notify(
                f"{name} exceeds the maximum file size of {admin.max_file_size_mb} MB",
                type="negative",
            )
            return
        if not await save_uploaded_file(
            session_id,
            e.file,
            upload,
            max_files=MAX_UPLOAD_FILES_PER_REQUEST,
            max_file_size_bytes=admin.max_file_size_mb * 1024 * 1024,
        ):
            return
        ui.notify(f"Uploaded: {name}", type="positive")
        logger.info("Successfully uploaded %s (%d bytes)", name, e.file.size())
    except (ValueError, OSError) as exc:
        logger.error("Upload failed: %s", exc, exc_info=True)
        ui.notify(f"Upload failed: {exc}", type="negative")
    finally:
        finish_upload(session_id, upload)


class _JobUpload(ui.upload):
    def __init__(self, session_id: str, max_file_size_mb: int) -> None:
        self._upload_session_id = session_id
        super().__init__(
            label=f"Upload Data Files (Optional - Max {max_file_size_mb} MB per file)",
            multiple=True,
            auto_upload=True,
            on_upload=self._uploaded,
            max_file_size=max_file_size_mb * 1024 * 1024,
            max_files=MAX_UPLOAD_FILES_PER_REQUEST,
            on_rejected=lambda: ui.notify(
                f"Upload at most {MAX_UPLOAD_FILES_PER_REQUEST} files "
                f"up to {max_file_size_mb} MB per file",
                type="negative",
            ),
        )
        self.props(':field-name="file => encodeURIComponent(file.__key)"')
        self.on(
            "removed",
            self._removed,
            js_handler="files => emit(files.map(({__key}) => ({__key})))",
        )

    def _uploaded(self, event: UploadEventArguments) -> Awaitable[None]:
        return _handle_upload(event, self._upload_session_id)

    def _removed(self, event: GenericEventArguments) -> None:
        payload: object = event.args
        if not isinstance(payload, list):
            return
        removed: list[str] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            key = item.get("__key")
            if isinstance(key, str):
                removed.append(key)
        try:
            remove_uploaded_files(self._upload_session_id, removed)
        except OSError:
            logger.exception("Could not remove an uploaded file")
            ui.notify("Could not remove an uploaded file. Please try again.", type="negative")

    def reset(self) -> Self:
        if self.enabled:
            clear_uploaded_files(self._upload_session_id)
        return super().reset()


@ui.page("/new")
@require_auth
async def new_job_page() -> None:
    """Job submission form."""
    from openscientist import web_app

    job_manager = web_app.get_job_manager()
    user_can_start_jobs = can_current_user_start_jobs()
    user_id = get_current_user_id()
    client = ui.context.client
    session_id = _build_upload_session_id(user_id, client)
    client.on_delete(lambda: clear_uploaded_files(session_id))

    is_configured, provider_name, config_errors = check_provider_config()
    admin = await current_admin_settings()
    max_file_size_mb = admin.max_file_size_mb
    iteration_cap = admin.max_iterations
    render_navigator(active_page="new", show_new_job=is_configured)

    if not user_can_start_jobs:
        await render_pending_approval_notice(user_id)
        ui.button("Back to Jobs", on_click=lambda: ui.navigate.to("/jobs")).props(
            "outline color=primary"
        ).classes("mt-4")
        return

    if not is_configured:
        render_config_error_banner(provider_name, config_errors, show_back_button=True)
        return

    # The page height minus the header (4.5rem) and the page padding, so the card centres.
    with (
        ui.column()
        .classes("w-full items-center justify-center")
        .style("min-height: calc(100vh - 6.5rem)"),
        ui.card().classes("w-full max-w-2xl p-6 gap-4"),
    ):
        with ui.row().classes("w-full items-center justify-between gap-2"):
            ui.label("New Job").classes("text-h6")
            modes = {_DISCOVERY: "Discovery job"}
            if admin.osai_enabled:
                modes[_OSAI] = "Work with OSAI"
            mode = ui.toggle(modes, value=_DISCOVERY).props(
                "no-caps rounded unelevated toggle-color=primary"
            )
            mode.set_visibility(len(modes) > 1)

        with (
            ui.row()
            .classes("w-full items-start gap-3 p-3 rounded bg-indigo-50 border border-indigo-200")
            .bind_visibility_from(mode, "value", value=_OSAI)
        ):
            ui.icon("auto_awesome", color="indigo", size="md")
            ui.label(
                "OSAI searches the literature for your goal and drafts a research plan: a "
                "precise research question, and runs of specialised agents with the skills "
                "and tools each needs. You review and edit the plan, then launch its runs."
            ).classes("text-sm text-indigo-900 flex-1")

        research_question = (
            ui.textarea(
                label="Research Question",
                placeholder="e.g., What interesting patterns can be found in the attached data, and what biological mechanisms explain them?",
                validation={"Too short": lambda value: len(value) >= 10},
            )
            .classes("w-full")
            .props("outlined autogrow input-style={'minHeight': '72px'}")
        )

        def show_mode(value: str) -> None:
            if value == _OSAI:
                research_question.label = "Your goal: a question, a prompt or a research interest"
                research_question.props(
                    "placeholder='e.g., I want to understand how gut microbiota affect anxiety "
                    "in mice, and what my attached behaviour data says about it'"
                )
            else:
                research_question.label = "Research Question"
                research_question.props(
                    "placeholder='e.g., What interesting patterns can be found in the "
                    "attached data, and what biological mechanisms explain them?'"
                )

        mode.on_value_change(lambda e: show_mode(e.value))

        _JobUpload(session_id, max_file_size_mb).classes("w-full os-compact-upload")

        ui.separator().bind_visibility_from(mode, "value", value=_DISCOVERY)

        with (
            ui.row()
            .classes("w-full items-start gap-x-8 gap-y-4")
            .bind_visibility_from(mode, "value", value=_DISCOVERY)
        ):
            max_iterations = (
                ui.number(
                    label="Max Iterations",
                    value=min(10, iteration_cap),
                    min=min(2, iteration_cap),
                    max=iteration_cap,
                    step=1,
                    validation={
                        f"At most {iteration_cap}": lambda value: (
                            value is None or value <= iteration_cap
                        )
                    },
                )
                .classes("w-28")
                .props("outlined dense")
            )

            with ui.column().classes("flex-1 gap-3"):
                with ui.column().classes("gap-0"):
                    use_hypotheses = ui.switch("Hypothesis Generation", value=False)
                    ui.label("Track scientific hypotheses across iterations.").classes(
                        "text-sm text-gray-600 ml-12"
                    )

                with ui.column().classes("gap-0"):
                    coinvestigate_mode = ui.switch("Coinvestigate Mode", value=False)
                    ui.label("Pauses after each iteration for your feedback.").classes(
                        "text-sm text-gray-600 ml-12"
                    )
                    ui.label(
                        "Stay near your computer. Auto-continues after 15 min without a response."
                    ).classes("text-xs text-orange-700 ml-12")

        with ui.row().classes("w-full justify-end"):

            async def on_submit() -> None:
                if not submit_button.enabled:
                    return
                submit_button.disable()
                try:
                    if mode.value == _OSAI:
                        await _start_osai(
                            job_manager=job_manager,
                            session_id=session_id,
                            goal=research_question,
                        )
                    else:
                        await _submit_job(
                            job_manager=job_manager,
                            session_id=session_id,
                            research_question=research_question,
                            max_iterations=max_iterations,
                            use_hypotheses=use_hypotheses,
                            coinvestigate_mode=coinvestigate_mode,
                        )
                finally:
                    submit_button.enable()

            submit_button = ui.button("Start Discovery", on_click=on_submit).props("color=primary")

            def name_the_submit() -> None:
                submit_button.text = "Start OSAI" if mode.value == _OSAI else "Start Discovery"

            mode.on_value_change(name_the_submit)
