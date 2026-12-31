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
from openscientist.datasets import (
    DatasetError,
    UnavailableDatasetsError,
    dataset_rows,
    picker_datasets,
)
from openscientist.exceptions import BudgetExceededError, IterationLimitError
from openscientist.job.rules import MIN_QUESTION_LENGTH, default_iterations, fewest_iterations
from openscientist.prior_jobs import (
    MAX_PRIOR_JOBS,
    PRIOR_JOBS_MOUNT,
    PriorJobError,
    picker_prior_jobs,
)
from openscientist.providers import check_provider_config
from openscientist.sizes import format_size
from openscientist.upload_limits import MAX_UPLOAD_FILES_PER_REQUEST
from openscientist.webapp_components.components.banners import (
    render_config_error_banner,
    render_pending_approval_notice,
)
from openscientist.webapp_components.components.common import render_page_title
from openscientist.webapp_components.components.dialogs import render_dialog_title
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    shown_from,
)
from openscientist.webapp_components.pages.datasets_list import granted_datasets_table
from openscientist.webapp_components.utils.client_guard import safe_run_javascript
from openscientist.webapp_components.utils.job_draft import CLEAR_DRAFT, keep_job_draft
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


def _question_error(value: str) -> str | None:
    question = value.strip()
    if not question:
        return "Please enter a research question"
    if len(question) < MIN_QUESTION_LENGTH:
        return "Too short"
    return None


class _IterationsInput(ui.number):
    def __init__(self, iteration_cap: int) -> None:
        self._lowest = fewest_iterations(iteration_cap)
        self._highest = iteration_cap
        super().__init__(
            label="Max Iterations",
            value=default_iterations(iteration_cap),
            min=self._lowest,
            max=iteration_cap,
            step=1,
            validation=self._iterations_error,
        )
        # An error that changes while the field is being emptied and retyped makes
        # NiceGUI send the empty value back over the new digits.
        self.without_auto_validation()

    def _iterations_error(self, value: float | None) -> str | None:
        if value is None:
            return "Enter a number"
        if value > self._highest:
            return f"At most {self._highest}"
        if value < self._lowest:
            return f"At least {self._lowest}"
        if value != int(value):
            return "No decimals"
        return None

    def sanitize(self) -> None:
        """On blur, validate the typed number where NiceGUI would clamp it to the limits."""
        self.validate()


async def _submit_job(
    *,
    job_manager: Any,
    session_id: str,
    research_question: ui.textarea,
    max_iterations: ui.number,
    use_hypotheses: ui.switch,
    coinvestigate_mode: ui.switch,
    picked_datasets: dict[str, dict[str, object]] | None = None,
    picked_prior_jobs: dict[str, dict[str, object]] | None = None,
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

    fields: tuple[ui.textarea | ui.number, ...] = (research_question, max_iterations)
    invalid = [field for field in fields if not field.validate()]
    if invalid:
        # Quasar focuses without scrolling, which on a phone leaves the message out of view.
        invalid[0].run_method("focus")
        ui.run_javascript(f'getHtmlElement({invalid[0].id}).scrollIntoView({{block: "center"}})')
        return

    question = research_question.value.strip()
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
            picked_datasets=[uuid.UUID(identifier) for identifier in (picked_datasets or {})],
            prior_jobs=[uuid.UUID(identifier) for identifier in (picked_prior_jobs or {})],
        )
        ui.notify(f"Job {job_id} created and started!", type="positive")
        clear_uploaded_files(session_id)
        safe_run_javascript(CLEAR_DRAFT)
        ui.navigate.to(f"/job/{job_id}")
    except UnavailableDatasetsError as refusal:
        names = [
            str((picked_datasets or {}).get(str(identifier), {}).get("name", "A picked dataset"))
            for identifier in refusal.dataset_ids
        ]
        ui.notify(f"You no longer have access to {', '.join(sorted(names))}", type="negative")
    except (DatasetError, PriorJobError) as refusal:
        ui.notify(str(refusal), type="negative")
    except (BudgetExceededError, IterationLimitError) as exc:
        logger.warning("Job creation refused by an admin limit: %s", exc)
        message = str(exc)
        if not await costs_visible(is_current_user_admin()):
            message = hide_cost_amounts(message) or message
        ui.notify(message, type="negative")
    except Exception as exc:
        logger.error("Error creating job: %s", exc, exc_info=True)
        _notify_creation_error(exc)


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


def _render_dataset_picker(user_id: uuid.UUID, picked: dict[str, dict[str, object]]) -> None:
    with ui.column().classes("w-full gap-1"):
        ui.label("Datasets").classes("text-subtitle2 font-bold")
        with ui.row().classes("items-center gap-2"):
            count = ui.label().classes("text-sm text-gray-600")
            add_button = ui.button("Add datasets", icon="add").props(
                "outline dense no-caps color=primary"
            )
        chips = ui.row().classes("gap-2 mt-1")
        ui.label(
            "Only users with access to every dataset you pick can be given access "
            "to this job, and it cannot be made public."
        ).classes("text-xs text-orange-700 mt-1")

    def remove(identifier: str) -> None:
        picked.pop(identifier, None)
        show_picked()

    def show_picked() -> None:
        count.set_text(
            f"{len(picked)} dataset{'s' if len(picked) != 1 else ''} picked"
            if picked
            else "No datasets picked. The job reads only your uploads."
        )
        add_button.set_text("Change datasets" if picked else "Add datasets")
        chips.clear()
        with chips:
            for identifier, row in picked.items():
                with ui.chip(
                    f"{row['name']} · v{row['version']}",
                    icon="dataset",
                    removable=True,
                    on_value_change=lambda event, identifier=identifier: remove(identifier),
                ).props("outline color=primary"):
                    ui.tooltip(f"/datasets/{row['slug']}")

    async def open_picker() -> None:
        with ui.dialog() as dialog, ui.card().classes("w-[860px] max-w-[95vw]"):
            render_dialog_title(dialog, "Add Datasets").classes("text-h6")
            with ui.row().classes("w-full items-center gap-3"):
                sort = ui.select(
                    {
                        "recent": "Recently used by you",
                        "name": "Name",
                        "size": "Size, largest first",
                    },
                    value="recent",
                    label="Sort",
                ).props("outlined dense")
                only = ui.switch("Picked only")

            async def load(search: str, offset: int, limit: int) -> TablePage:
                rows, total = await picker_datasets(
                    user_id,
                    search,
                    offset,
                    limit,
                    sort=str(sort.value),
                    picked=[uuid.UUID(str(row["id"])) for row in table.selected]
                    if only.value
                    else None,
                )
                return TablePage(
                    [
                        {
                            "id": str(row.id),
                            "slug": row.slug,
                            "name": row.name,
                            "description": row.description,
                            "version": row.version,
                            "size": format_size(row.size_bytes),
                            "used": row.last_used.strftime("%Y-%m-%d")
                            if row.last_used
                            else "never",
                        }
                        for row in rows
                    ],
                    total,
                )

            table = PagedTable(
                load,
                columns=[
                    {
                        "name": "name",
                        "label": "Dataset",
                        "field": "name",
                        "align": "left",
                        **shown_from("phone", wraps=True),
                    },
                    {
                        "name": "version",
                        "label": "Version",
                        "field": "version",
                        "align": "center",
                        "headerStyle": "width: 5.5rem",
                        **shown_from("tablet"),
                    },
                    {
                        "name": "size",
                        "label": "Size",
                        "field": "size",
                        "align": "right",
                        "headerStyle": "width: 6.5rem",
                        **shown_from("tablet"),
                    },
                    {
                        "name": "used",
                        "label": "You last used it",
                        "field": "used",
                        "align": "left",
                        "headerStyle": "width: 9.5rem",
                        **shown_from("tablet"),
                    },
                ],
                row_key="id",
                search_placeholder="Search by name or description",
                empty="No datasets available.",
                error_message="Could not load datasets.",
                selection="multiple",
                marker="dataset-picker",
            )
            table.table.props("flat bordered table-style='table-layout: fixed'")
            table.table.add_slot(
                "body-cell-name",
                """
                <q-td :props="props" style="max-width: 0">
                  <div class="text-sm font-medium">{{ props.row.name }}</div>
                  <div class="text-xs text-gray-600 ellipsis">{{ props.row.description }}</div>
                  <q-tooltip max-width="28rem">{{ props.row.description }}</q-tooltip>
                </q-td>
            """,
            )
            table.table.selected = list(picked.values())

            async def selection_changed() -> None:
                if only.value:
                    await table.reload()

            table.table.on_select(selection_changed)
            sort.on_value_change(table.show_first_page)
            only.on_value_change(table.show_first_page)

            def pick_shown() -> None:
                chosen = {str(row["id"]): row for row in table.selected}
                chosen.update((str(row["id"]), row) for row in table.table.rows)
                table.table.selected = list(chosen.values())

            def clear() -> Awaitable[None] | None:
                table.clear_selection()
                return table.show_first_page() if only.value else None

            def done() -> None:
                picked.clear()
                picked.update((str(row["id"]), row) for row in table.selected)
                show_picked()
                dialog.close()

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Pick all shown", on_click=pick_shown).props("flat no-caps")
                ui.button("Clear", on_click=clear).props("flat no-caps")
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Done", on_click=done).props("color=primary")
        dialog.open()
        await table.show_first_page()

    add_button.on_click(open_picker)
    show_picked()


def _render_prior_job_picker(user_id: uuid.UUID, picked: dict[str, dict[str, object]]) -> None:
    with ui.column().classes("w-full gap-1"):
        ui.label("Earlier jobs").classes("text-subtitle2 font-bold")
        with ui.row().classes("items-center gap-2"):
            count = ui.label().classes("text-sm text-gray-600")
            add_button = ui.button("Add earlier jobs", icon="add").props(
                "outline dense no-caps color=primary"
            )
        chips = ui.row().classes("gap-2 mt-1")

    def remove(identifier: str) -> None:
        picked.pop(identifier, None)
        show_picked()

    def show_picked() -> None:
        count.set_text(
            f"{len(picked)} earlier job{'s' if len(picked) != 1 else ''} picked. The agent "
            "reads their reports, findings and data."
            if picked
            else "No earlier jobs picked."
        )
        add_button.set_text("Change earlier jobs" if picked else "Add earlier jobs")
        chips.clear()
        with chips:
            for identifier, row in picked.items():
                with ui.chip(
                    str(row["title"]),
                    icon="history",
                    removable=True,
                    on_value_change=lambda event, identifier=identifier: remove(identifier),
                ).props("outline color=primary"):
                    ui.tooltip(f"{PRIOR_JOBS_MOUNT}/{identifier}")

    async def open_picker() -> None:
        with ui.dialog() as dialog, ui.card().classes("w-[860px] max-w-[95vw]"):
            render_dialog_title(dialog, "Add Earlier Jobs").classes("text-h6")
            ui.label(
                f"Ended jobs you can see, at most {MAX_PRIOR_JOBS}. A job someone stops "
                "sharing with you leaves the runs started after that."
            ).classes("text-sm text-gray-600")

            async def load(search: str, offset: int, limit: int) -> TablePage:
                rows, total = await picker_prior_jobs(user_id, search, offset, limit)
                return TablePage(
                    [
                        {
                            "id": str(row.id),
                            "title": row.title,
                            "status": row.status.capitalize(),
                            "ended": row.ended_at.strftime("%Y-%m-%d") if row.ended_at else "",
                        }
                        for row in rows
                    ],
                    total,
                )

            table = PagedTable(
                load,
                columns=[
                    {
                        "name": "title",
                        "label": "Job",
                        "field": "title",
                        "align": "left",
                        **shown_from("phone", wraps=True),
                    },
                    {
                        "name": "status",
                        "label": "Status",
                        "field": "status",
                        "align": "left",
                        "headerStyle": "width: 7rem",
                    },
                    {
                        "name": "ended",
                        "label": "Ended",
                        "field": "ended",
                        "align": "left",
                        "headerStyle": "width: 7rem",
                        **shown_from("tablet"),
                    },
                ],
                row_key="id",
                search_placeholder="Search by title or question",
                empty="No ended jobs to read.",
                error_message="Could not load your jobs.",
                selection="multiple",
                marker="prior-job-picker",
            )
            table.table.props("flat bordered table-style='table-layout: fixed'")
            table.table.add_slot(
                "body-cell-title",
                """
                <q-td :props="props" style="max-width: 0">
                  <div class="text-sm line-clamp-3">{{ props.row.title }}</div>
                  <q-tooltip max-width="28rem">{{ props.row.title }}</q-tooltip>
                </q-td>
            """,
            )
            table.table.selected = list(picked.values())

            def done() -> None:
                if len(table.selected) > MAX_PRIOR_JOBS:
                    ui.notify(f"A job reads at most {MAX_PRIOR_JOBS} earlier jobs", type="negative")
                    return
                picked.clear()
                picked.update((str(row["id"]), row) for row in table.selected)
                show_picked()
                dialog.close()

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Clear", on_click=table.clear_selection).props("flat no-caps")
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Done", on_click=done).props("color=primary")
        dialog.open()
        await table.show_first_page()

    add_button.on_click(open_picker)
    show_picked()


async def _render_datasets_line(user_id: uuid.UUID) -> None:
    """How many datasets a new job gets, with View listing them, nothing while there are none."""
    _, total = await dataset_rows(user_id, "", 0, 1)
    if total == 0:
        return
    with ui.dialog() as dialog, ui.card().classes("w-[960px] max-w-full"):
        render_dialog_title(dialog, "Datasets of the Job").classes("text-h6")
        ui.label(
            "The job reads each dataset you have access to, at its latest version, "
            "read-only under /datasets."
        ).classes("text-sm text-gray-600")
        datasets = granted_datasets_table(user_id, new_tab=True)
        with ui.row().classes("w-full justify-end"):
            ui.button("Close", on_click=dialog.close).props("flat")

    async def view() -> None:
        dialog.open()
        await datasets.show_first_page()

    with ui.row().classes("items-center gap-2 text-sm text-gray-700"):
        ui.icon("dataset", size="sm").classes("text-gray-500")
        ui.label(
            f"This job gets {total} dataset{'' if total == 1 else 's'} read-only under /datasets."
        )
        ui.button("View", on_click=view).props("flat dense no-caps color=primary")


_TITLE = "Submit discovery job"


@ui.page("/new")
@require_auth
async def new_job_page() -> None:
    """Job submission form."""
    ui.page_title("New - OpenScientist")
    from openscientist import web_app

    job_manager = web_app.get_job_manager()
    user_can_start_jobs = can_current_user_start_jobs()
    user_id = get_current_user_id()
    client = ui.context.client
    session_id = _build_upload_session_id(user_id, client)
    client.on_delete(lambda: clear_uploaded_files(session_id))

    is_configured, provider_name, config_errors = check_provider_config()
    admin = await current_admin_settings()
    picked_datasets: dict[str, dict[str, object]] = {}
    picked_prior_jobs: dict[str, dict[str, object]] = {}
    max_file_size_mb = admin.max_file_size_mb
    iteration_cap = admin.max_iterations
    render_navigator(active_page="new", show_new_job=is_configured)

    if not user_can_start_jobs:
        render_page_title(_TITLE)
        await render_pending_approval_notice(user_id)
        ui.button("Back to Jobs", on_click=lambda: ui.navigate.to("/jobs")).props(
            "outline color=primary"
        ).classes("mt-4")
        return

    if not is_configured:
        render_page_title(_TITLE)
        render_config_error_banner(provider_name, config_errors, show_back_button=True)
        return

    with (
        ui.column().classes("w-full items-center"),
        ui.card().classes("w-full max-w-2xl p-6 gap-4"),
    ):
        render_page_title(_TITLE, visible=True)
        research_question = (
            ui.textarea(
                label="Research Question",
                placeholder="e.g., What interesting patterns can be found in the attached data, and what biological mechanisms explain them?",
                validation=_question_error,
            )
            .classes("w-full")
            .props("outlined autogrow input-style={'minHeight': '72px'}")
        )

        _JobUpload(session_id, max_file_size_mb).classes("w-full os-compact-upload")
        if user_id is not None:
            if admin.dataset_access == "picked":
                _render_dataset_picker(uuid.UUID(user_id), picked_datasets)
            else:
                await _render_datasets_line(uuid.UUID(user_id))
            _render_prior_job_picker(uuid.UUID(user_id), picked_prior_jobs)

        ui.separator()

        with ui.row().classes("w-full items-start gap-x-8 gap-y-4"):
            max_iterations = _IterationsInput(iteration_cap).classes("w-28").props("outlined dense")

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

        if user_id is not None:
            keep_job_draft(
                user_id,
                {
                    "question": research_question,
                    "iterations": max_iterations,
                    "hypotheses": use_hypotheses,
                    "coinvestigate": coinvestigate_mode,
                },
            )

        with ui.row().classes("w-full justify-end"):

            async def on_submit() -> None:
                if not submit_button.enabled:
                    return
                submit_button.disable()
                try:
                    await _submit_job(
                        job_manager=job_manager,
                        session_id=session_id,
                        research_question=research_question,
                        max_iterations=max_iterations,
                        use_hypotheses=use_hypotheses,
                        coinvestigate_mode=coinvestigate_mode,
                        picked_datasets=picked_datasets,
                        picked_prior_jobs=picked_prior_jobs,
                    )
                finally:
                    submit_button.enable()

            submit_button = ui.button("Start Discovery", on_click=on_submit).props("color=primary")
