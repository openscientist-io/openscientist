"""The admin's Datasets tab: registering datasets and versions, and granting them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from functools import partial
from uuid import UUID

from nicegui import background_tasks, ui
from nicegui.events import GenericEventArguments
from sqlalchemy import String, select

from openscientist.admin_settings import current_admin_settings
from openscientist.database.models import Dataset
from openscientist.dataset_downloads import (
    catalog_offered,
    catalog_rows,
    register_present_entry,
    request_download,
)
from openscientist.datasets import (
    DatasetError,
    DatasetText,
    add_version,
    dataset_holders,
    dataset_rows,
    dataset_view,
    delete_dataset,
    grant_dataset,
    grantable_among,
    grantable_users,
    held_source_keys,
    holder_count,
    holders_among,
    register_dataset,
    revoke_dataset,
    slug_problem,
    suggested_slug,
    update_dataset,
)
from openscientist.job_container.launcher_client import (
    DatasetMeasureResponse,
    LauncherClient,
    LauncherError,
    LauncherNotFoundError,
)
from openscientist.sizes import format_size
from openscientist.webapp_components.components.common import (
    counted,
    icon_button_template,
    render_dialog_actions,
    render_search_action,
    render_search_actions,
    render_user_name_slot,
)
from openscientist.webapp_components.components.dialogs import (
    change_each,
    open_confirm_dialog,
    render_dialog_title,
)
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    TickedAction,
    list_page,
    shown_from,
)
from openscientist.webapp_components.pages.settings_panel import DATASET_ACCESS_LABELS
from openscientist.webapp_components.utils.permissions import (
    AdminAccess,
    admin_access,
    admin_actor,
    admin_user_id,
)

logger = logging.getLogger(__name__)

Reload = Callable[[], Awaitable[None]]

# Every open picker shares these, so admins paging through directories walk
# at most two at a time and leave the launcher's other measure threads free.
_PICKER_WALKS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dataset-picker")
_MEASURING = "measuring…"
_CATALOG_REFRESH_SECONDS = 3.0

_NAME_COLUMN: dict[str, object] = {
    "name": "name",
    "label": "Name",
    "field": "name",
    "align": "left",
    **shown_from("phone", wraps=True),
}
_EMAIL_COLUMN: dict[str, object] = {
    "name": "email",
    "label": "Email",
    "field": "email",
    "align": "left",
    **shown_from("tablet", wraps=True),
}

_COLUMNS: list[dict[str, object]] = [
    _NAME_COLUMN,
    {
        "name": "description",
        "label": "Description",
        "field": "description",
        "align": "left",
        "style": "max-width: 28rem; white-space: normal",
        **shown_from("desktop"),
    },
    {
        "name": "mount",
        "label": "Path in jobs",
        "field": "mount",
        "align": "left",
        **shown_from("laptop", wraps=True),
    },
    {
        "name": "version",
        "label": "Version",
        "field": "version",
        "align": "center",
        **shown_from("tablet"),
    },
    {
        "name": "size",
        "label": "Size",
        "field": "size",
        "align": "right",
        **shown_from("tablet"),
    },
    {
        "name": "users",
        "label": "Users with access",
        "field": "users",
        "align": "center",
        **shown_from("tablet"),
    },
]

_CATALOG_COLUMNS: list[dict[str, object]] = [
    _NAME_COLUMN,
    {
        "name": "source",
        "label": "Source",
        "field": "source",
        "align": "left",
        **shown_from("tablet"),
    },
    {
        "name": "release",
        "label": "Release",
        "field": "release",
        "align": "left",
        **shown_from("laptop"),
    },
    {
        "name": "size",
        "label": "Download",
        "field": "download_size",
        "align": "right",
        **shown_from("tablet"),
    },
    {
        "name": "disk",
        "label": "Space needed",
        "field": "disk_size",
        "align": "right",
        **shown_from("laptop"),
    },
    {
        "name": "licence",
        "label": "Licence",
        "field": "licence",
        "align": "left",
        **shown_from("laptop"),
    },
    {
        "name": "status",
        "label": "State",
        "field": "status",
        "align": "left",
        "style": "max-width: 16rem; white-space: normal",
    },
    {"name": "actions", "label": "", "field": "action", "align": "right"},
]

_CATALOG_SOURCE_SLOT = r"""
<q-td :props="props">
  <a :href="props.row.source_url" target="_blank" rel="noopener noreferrer"
     class="text-cyan-700">{{ props.value }}</a>
</q-td>
"""

_CATALOG_STATUS_SLOT = r"""
<q-td :props="props">
  <div class="row items-center no-wrap q-gutter-xs">
    <q-spinner v-if="props.row.action === 'progress'" size="xs" color="primary" />
    <span>{{ props.value }}</span>
  </div>
  <div v-if="props.row.error" class="text-negative text-caption">{{ props.row.error }}</div>
</q-td>
"""

_DOWNLOAD_BUTTON = icon_button_template(
    """v-if="props.row.action === 'download'" flat dense round color="primary" icon="download"
       @click="$parent.$emit('download', props.row)" """,
    "props.row.state === 'failed' ? 'Download again' : 'Download'",
)

_CATALOG_ACTIONS_SLOT = f"""
<q-td :props="props" auto-width>{_DOWNLOAD_BUTTON}
  <q-btn v-if="props.row.action === 'register'" flat dense color="primary" icon="add"
         label="Register" @click="$parent.$emit('register', props.row)" />
</q-td>
"""

_DIRECTORY_COLUMNS: list[dict[str, object]] = [
    {
        "name": "key",
        "label": "Directory",
        "field": "key",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {
        "name": "size",
        "label": "Size",
        "field": "size",
        "align": "right",
        **shown_from("tablet"),
    },
    {
        "name": "files",
        "label": "Files",
        "field": "files",
        "align": "right",
        **shown_from("tablet"),
    },
]

_HOLDER_COLUMNS: list[dict[str, object]] = [
    _NAME_COLUMN,
    _EMAIL_COLUMN,
    {
        "name": "since",
        "label": "Since",
        "field": "since",
        "align": "left",
        **shown_from("tablet"),
    },
]

_CANDIDATE_COLUMNS: list[dict[str, object]] = [_NAME_COLUMN, _EMAIL_COLUMN]


_NAME_SLOT = r"""
<q-td :props="props">
  <a :href="'/dataset/' + props.row.slug" class="os-table-link text-cyan-700 font-medium">{{ props.value }}</a>
</q-td>
"""

_MOUNT_SLOT = r"""
<q-td :props="props"><code class="text-xs">{{ props.value }}</code></q-td>
"""


def _dataset_sources() -> tuple[bool, list[str]]:
    sources = LauncherClient().dataset_sources()
    return sources["configured"], sources["keys"]


def _measure(key: str) -> DatasetMeasureResponse:
    return LauncherClient().measure_dataset(key)


async def _free_source_keys() -> list[str] | None:
    """The source directories no live version holds, or None after telling the admin why not."""
    access = await admin_access()
    if access is None:
        return None
    try:
        configured, keys = await asyncio.to_thread(_dataset_sources)
    except LauncherError as exc:
        logger.error("Cannot list the dataset source: %s", exc)
        ui.notify(f"Couldn't read the dataset source: {exc.message}", type="negative")
        return None
    if not configured:
        ui.notify("The launcher has no dataset source (DATASETS_ROOT)", type="warning")
        return None
    async with access.session() as session:
        held = await held_source_keys(session)
    return [key for key in keys if key not in held]


def _directory_picker(
    dialog: ui.dialog, free: list[str], on_pick: Callable[[str | None], object] | None = None
) -> PagedTable:
    """A table of the ``free`` directories with one row tickable, telling
    ``on_pick`` the ticked one. Rows show at once and their sizes fill in as
    the shown pages are measured, which stops when ``dialog`` closes."""
    measures: dict[str, tuple[str, int | str]] = {}
    started: set[str] = set()
    closed = False

    def close(event: object) -> None:
        nonlocal closed
        closed = closed or not dialog.value

    dialog.on_value_change(close)

    def walk(key: str) -> DatasetMeasureResponse | None:
        return None if closed else _measure(key)

    async def measure(key: str) -> None:
        try:
            found = await asyncio.get_running_loop().run_in_executor(_PICKER_WALKS, walk, key)
        except LauncherNotFoundError:
            measures[key] = ("removed", "removed")
        except LauncherError as exc:
            logger.error("Cannot measure dataset source %s: %s", key, exc)
            measures[key] = ("unknown", "unknown")
        else:
            if found is None:
                return
            measures[key] = (format_size(found["size_bytes"]), found["file_count"])
        if not closed:
            await picker.reload()

    async def load(search: str, offset: int, limit: int) -> TablePage:
        wanted = search.casefold()
        page = list_page([{"key": key} for key in free if wanted in key.casefold()], offset, limit)
        rows = []
        for row in page.rows:
            key = str(row["key"])
            if key not in started and not closed:
                started.add(key)
                background_tasks.create(measure(key), name=f"measure dataset source {key}")
            size, files = measures.get(key, (_MEASURING, ""))
            rows.append({**row, "size": size, "files": files})
        return TablePage(rows, page.total)

    def setup(table: ui.table) -> None:
        if on_pick is not None:
            pick = on_pick
            table.on_select(
                lambda event: pick(str(event.selection[0]["key"]) if event.selection else None)
            )

    picker = PagedTable(
        load,
        columns=_DIRECTORY_COLUMNS,
        row_key="key",
        search_placeholder="Search directories",
        empty="Every directory in the dataset source already belongs to a dataset.",
        error_message="Couldn't list the directories. Check server logs.",
        marker="dataset-directories",
        setup=setup,
        dense=True,
        selection="single",
    )
    return picker


def _picked(picker: PagedTable) -> str | None:
    """The directory ticked in a ``_directory_picker``, or None."""
    return next((str(row["key"]) for row in picker.selected), None)


class _MeasureStatus:
    """A hidden spinner line in a dialog, shown while the launcher measures a directory."""

    def __init__(self) -> None:
        with ui.row().classes("items-center gap-2 text-sm text-gray-600") as self._row:
            ui.spinner(size="sm")
            self._label = ui.label()
        self._row.set_visibility(False)

    async def measured(self, key: str, confirm: ui.button) -> DatasetMeasureResponse | None:
        """The launcher's measure of ``key``, or None after telling the admin why not."""
        self._label.set_text(f"Measuring {key}. A large directory takes a while.")
        self._row.set_visibility(True)
        confirm.disable()
        try:
            return await asyncio.to_thread(_measure, key)
        except LauncherNotFoundError:
            ui.notify(f"{key} is no longer in the dataset source", type="negative")
        except LauncherError as exc:
            logger.error("Cannot measure dataset source %s: %s", key, exc)
            ui.notify(f"Couldn't measure {key}: {exc.message}", type="negative")
        finally:
            self._row.set_visibility(False)
            confirm.enable()
        return None


@dataclass(frozen=True)
class _TickedDataset:
    id: UUID
    slug: str
    name: str


async def _ticked_dataset(access: AdminAccess, ticked: list[str]) -> _TickedDataset | None:
    """The dataset with the one id in ``ticked``, None once it is deleted."""
    async with access.session() as session:
        found = (
            await session.execute(
                select(Dataset.id, Dataset.slug, Dataset.name).where(
                    Dataset.id.cast(String).in_(ticked), Dataset.deleted_at.is_(None)
                )
            )
        ).one_or_none()
    return None if found is None else _TickedDataset(*found.tuple())


def _text_fields(
    name: str = "", description: str = "", agent_notes: str = ""
) -> tuple[ui.input, ui.textarea, ui.textarea]:
    name_input = ui.input("Name", value=name).props("outlined dense").classes("w-full")
    description_input = (
        ui.textarea(
            "Description", value=description, placeholder="One or two sentences on what the data is"
        )
        .props("outlined autogrow counter maxlength=1024")
        .classes("w-full")
    )
    ui.label(
        "Users see it in their Datasets tab, and the agent of every job with the dataset "
        "sees it up front."
    ).classes("text-xs text-gray-600 -mt-2")
    notes_input = (
        ui.textarea(
            "Notes for the agent",
            value=agent_notes,
            placeholder="File formats, how to load them, caveats",
        )
        .props("outlined autogrow")
        .classes("w-full")
    )
    return name_input, description_input, notes_input


def _text_of(name: ui.input, description: ui.textarea, notes: ui.textarea) -> DatasetText:
    return DatasetText(
        name=str(name.value or ""),
        description=str(description.value or ""),
        agent_notes=str(notes.value or ""),
    )


async def _open_register_dialog(on_changed: Reload) -> None:
    free = await _free_source_keys()
    if free is None:
        return
    with ui.dialog() as dialog, ui.card().classes("w-[640px]"):
        render_dialog_title(dialog, "Register Dataset").classes("text-h6")
        ui.label("Directories in the dataset source that no dataset uses yet").classes(
            "text-subtitle2"
        )
        directory = _directory_picker(
            dialog, free, lambda key: slug.set_value(suggested_slug(key) if key else "")
        )
        name, description, notes = _text_fields()
        slug = ui.input("Path name").props("outlined dense").classes("w-full")
        mount = ui.label("Jobs see it read-only at /datasets/…").classes(
            "text-xs text-gray-600 -mt-2"
        )
        slug.on_value_change(
            lambda event: mount.set_text(f"Jobs see it read-only at /datasets/{event.value or '…'}")
        )
        status = _MeasureStatus()

        async def register() -> None:
            key = _picked(directory)
            if not key:
                ui.notify("Pick a directory", type="warning")
                return
            text = _text_of(name, description, notes)
            problem = slug_problem(str(slug.value or "")) or text.problem()
            if problem:
                ui.notify(problem, type="warning")
                return
            measure = await status.measured(key, confirm)
            if measure is None or not dialog.value:
                return
            actor = await admin_actor()
            if actor is None:
                return
            access, admin_id = actor
            try:
                async with access.session() as session:
                    await register_dataset(
                        session,
                        slug=str(slug.value),
                        text=text,
                        measure=measure,
                        admin_id=admin_id,
                    )
            except DatasetError as exc:
                ui.notify(str(exc), type="negative")
                return
            dialog.close()
            ui.notify(
                f"{text.name.strip()} registered. Only admins have access yet.", type="positive"
            )
            await on_changed()

        confirm = render_dialog_actions(
            on_confirm=register, on_cancel=dialog.close, confirm_label="Register"
        ).mark("register-dataset")
    dialog.open()
    await directory.show_first_page()


async def _open_version_dialog(dataset_id: UUID, name: str, on_changed: Reload) -> None:
    free = await _free_source_keys()
    if free is None:
        return
    with ui.dialog() as dialog, ui.card().classes("w-[560px]"):
        render_dialog_title(dialog, f"New Version of {name}").classes("text-h6")
        ui.label("Directory of the new version").classes("text-subtitle2")
        directory = _directory_picker(dialog, free)
        ui.label(
            "Jobs already created keep the version they started with. New jobs get this one. "
            "Everyone with access keeps it."
        ).classes("text-xs text-gray-600")
        status = _MeasureStatus()

        async def add() -> None:
            key = _picked(directory)
            if not key:
                ui.notify("Pick a directory", type="warning")
                return
            measure = await status.measured(key, confirm)
            if measure is None or not dialog.value:
                return
            actor = await admin_actor()
            if actor is None:
                return
            access, admin_id = actor
            try:
                async with access.session() as session:
                    number = await add_version(session, dataset_id, measure, admin_id)
            except DatasetError as exc:
                ui.notify(str(exc), type="negative")
                return
            dialog.close()
            ui.notify(f"Version {number} of {name} added", type="positive")
            await on_changed()

        confirm = render_dialog_actions(
            on_confirm=add, on_cancel=dialog.close, confirm_label="Add version"
        )
    dialog.open()
    await directory.show_first_page()


async def _open_edit_dialog(dataset_id: UUID, slug: str, on_changed: Reload) -> None:
    admin_id = await admin_user_id()
    if admin_id is None:
        return
    dataset = await dataset_view(admin_id, slug)
    if dataset is None:
        ui.notify("The dataset was deleted", type="warning")
        await on_changed()
        return
    with ui.dialog() as dialog, ui.card().classes("w-[640px]"):
        render_dialog_title(dialog, f"Edit {dataset.name}").classes("text-h6")
        name, description, notes = _text_fields(
            dataset.name, dataset.description, dataset.agent_notes
        )
        ui.label(f"The path {dataset.mount_path} cannot change, since jobs name it.").classes(
            "text-xs text-gray-600"
        )

        async def save() -> None:
            text = _text_of(name, description, notes)
            access = await admin_access()
            if access is None:
                return
            try:
                async with access.session() as session:
                    await update_dataset(session, dataset_id, text)
            except DatasetError as exc:
                ui.notify(str(exc), type="negative")
                return
            dialog.close()
            ui.notify(f"{text.name.strip()} saved", type="positive")
            await on_changed()

        render_dialog_actions(on_confirm=save, on_cancel=dialog.close, confirm_label="Save")
    dialog.open()


async def _open_delete_dialog(dataset_id: UUID, name: str, slug: str, on_changed: Reload) -> None:
    admin_id = await admin_user_id()
    if admin_id is None:
        return
    holders = await holder_count(admin_id, dataset_id)
    with ui.dialog() as dialog, ui.card().classes("w-[560px]"):
        render_dialog_title(dialog, "Delete Dataset").classes("text-h6")
        ui.label(f"Delete {name}?")
        with ui.column().classes("gap-1 mt-2 text-sm text-gray-700"):
            ui.label(
                f"• {holders} user{'' if holders == 1 else 's'} lose it from their Datasets "
                "tab, and no new job can use it."
            )
            ui.label(
                "• The files stay in the dataset source. OpenScientist never writes there, "
                "so remove them there if they should go. Their directories can be registered "
                "again."
            )
        confirm = ui.input(f"Type {slug} to confirm").props("outlined dense").classes("w-full mt-3")

        async def delete() -> None:
            if confirm.value != slug:
                return
            actor = await admin_actor()
            if actor is None:
                return
            access, admin_id = actor
            try:
                async with access.session() as session:
                    await delete_dataset(session, dataset_id, admin_id)
            except DatasetError as exc:
                ui.notify(str(exc), type="negative")
                return
            await _stop_runs(
                f"Stopped because the dataset {name} was deleted", dataset_id=dataset_id
            )
            dialog.close()
            ui.notify(f"{name} deleted", type="positive")
            await on_changed()

        button = render_dialog_actions(
            on_confirm=delete,
            on_cancel=dialog.close,
            confirm_label="Delete dataset",
            confirm_props="color=negative",
        )
        button.bind_enabled_from(confirm, "value", backward=lambda value: value == slug)
    dialog.open()


async def _stop_runs(reason: str, *, dataset_id: UUID) -> None:
    """Stop the runs mounting the dataset that a committed removal hid from their users."""
    from openscientist.web_app import get_job_manager

    await get_job_manager().stop_dataset_runs(reason, dataset_id=dataset_id)


async def _open_grants_dialog(dataset_id: UUID, name: str, on_changed: Reload) -> None:
    async def load_holders(search: str, offset: int, limit: int) -> TablePage | None:
        admin_id = await admin_user_id()
        if admin_id is None:
            return None
        rows, total = await dataset_holders(admin_id, dataset_id, search, offset, limit)
        return TablePage(
            [
                {
                    "id": str(holder.user_id),
                    "name": holder.name,
                    "email": holder.email,
                    "since": f"{holder.since:%Y-%m-%d}",
                }
                for holder in rows
            ],
            total,
        )

    async def load_candidates(search: str, offset: int, limit: int) -> TablePage | None:
        admin_id = await admin_user_id()
        if admin_id is None:
            return None
        rows, total = await grantable_users(admin_id, dataset_id, search, offset, limit)
        return TablePage(
            [{"id": str(user.user_id), "name": user.name, "email": user.email} for user in rows],
            total,
        )

    def setup_names(table: ui.table) -> None:
        table.add_slot("body-cell-name", render_user_name_slot())

    with ui.dialog() as dialog, ui.card().classes("w-[760px] max-w-full"):
        render_dialog_title(dialog, f"Access to {name}").classes("text-h6")
        ui.label("Admins have access to every dataset.").classes("text-sm text-gray-600")
        ui.label("Users with access").classes("text-subtitle2 font-bold mt-2")
        with render_search_actions() as holder_actions:
            remove_button = TickedAction(
                "remove-access",
                "delete",
                "negative",
                "Remove the access of the ticked users",
                lambda ticked: confirm_remove(ticked),
            )
        holders = PagedTable(
            load_holders,
            columns=_HOLDER_COLUMNS,
            row_key="id",
            search_placeholder="Search users with access by name or email",
            empty="No other user has access yet",
            error_message="Couldn't load the users with access. Check server logs.",
            marker="dataset-holders",
            setup=setup_names,
            dense=True,
            selection="multiple",
            ticked_actions=[remove_button],
            beside_search=holder_actions,
        )

        async def changed() -> None:
            await holders.reload()
            await candidates.reload()
            await on_changed()

        async def confirm_remove(ticked: list[str]) -> None:
            admin_id = await admin_user_id()
            if admin_id is None:
                return
            found = await holders_among(admin_id, dataset_id, ticked)
            if not found:
                holders.clear_selection()
                await changed()
                return
            one = len(found) == 1
            who = found[0].name if one else "them"
            detail = "Running jobs of theirs that use this dataset are stopped."
            if (await current_admin_settings()).dataset_access == "picked":
                detail += (
                    f" Jobs shared with {who} that use this dataset are hidden from them "
                    "until they get access again."
                )
            open_confirm_dialog(
                title="Remove access",
                question=f"Remove {who}'s access to {name}?"
                if one
                else f"Remove the access of these {len(found)} users to {name}?",
                items=[f"{holder.name} ({holder.email})" for holder in found],
                detail=detail,
                confirm_label="Remove access",
                run=partial(remove, {holder.user_id: holder.name for holder in found}),
            )

        async def remove(names: dict[UUID, str]) -> None:
            access = await admin_access()
            if access is None:
                return

            async def revoke(user_id: UUID) -> bool:
                try:
                    async with access.session() as session:
                        await revoke_dataset(session, dataset_id, user_id)
                except DatasetError:
                    return False
                return True

            removed = await change_each(
                names,
                revoke,
                done=lambda count: (
                    f"{counted(count, 'user')} no longer {'has' if count == 1 else 'have'} "
                    f"access to {name}"
                ),
                undone="Could not remove the access of",
            )
            holders.clear_selection()
            try:
                if removed:
                    await _stop_runs(
                        f"Stopped because access to the dataset {name} was removed",
                        dataset_id=dataset_id,
                    )
            finally:
                await changed()

        ui.separator()
        ui.label("Give Access").classes("text-subtitle2 font-bold")

        async def give(ticked: list[str]) -> None:
            actor = await admin_actor()
            if actor is None:
                return
            access, admin_id = actor
            found = await grantable_among(admin_id, dataset_id, ticked)

            async def grant(user_id: UUID) -> bool:
                try:
                    async with access.session() as session:
                        await grant_dataset(session, dataset_id, user_id, admin_id)
                except DatasetError:
                    return False
                return True

            if found:
                await change_each(
                    {user.user_id: user.name for user in found},
                    grant,
                    done=lambda count: (
                        f"{counted(count, 'user')} now {'has' if count == 1 else 'have'} "
                        f"access to {name}"
                    ),
                    undone="Could not give access to",
                )
            else:
                ui.notify("No ticked user can be given access any more", type="info")
            candidates.clear_selection()
            await changed()

        with render_search_actions() as candidate_actions:
            give_button = TickedAction(
                "give-access", "person_add", "primary", "Give the ticked users access", give
            )
        candidates = PagedTable(
            load_candidates,
            columns=_CANDIDATE_COLUMNS,
            row_key="id",
            search_placeholder="Search users by name or email",
            empty="Every other user has access already",
            error_message="Couldn't load the users. Check server logs.",
            marker="dataset-candidates",
            setup=setup_names,
            dense=True,
            selection="multiple",
            ticked_actions=[give_button],
            beside_search=candidate_actions,
        )
        with ui.row().classes("w-full justify-end mt-2"):
            ui.button("Close", on_click=dialog.close).props("flat")
    dialog.open()
    await holders.show_first_page()
    await candidates.show_first_page()


async def _open_catalog_dialog(on_changed: Reload) -> None:
    async def load(search: str, offset: int, limit: int) -> TablePage | None:
        actor = await admin_actor()
        if actor is None:
            return None
        access, admin_id = actor
        async with access.session() as session:
            rows = await catalog_rows(session, admin_id)
        return list_page([asdict(row) for row in rows], offset, limit)

    async def download(event: GenericEventArguments) -> None:
        key, name = str(event.args["key"]), str(event.args["name"])
        actor = await admin_actor()
        if actor is None:
            return
        access, admin_id = actor
        try:
            async with access.session() as session:
                await request_download(session, key, admin_id)
        except DatasetError as exc:
            ui.notify(str(exc), type="warning")
        except LauncherError as exc:
            logger.error("Cannot download catalog entry %s: %s", key, exc)
            ui.notify(f"Couldn't start the download of {name} ({exc.message})", type="negative")
        await catalog.reload()

    async def register(event: GenericEventArguments) -> None:
        key, name = str(event.args["key"]), str(event.args["name"])
        actor = await admin_actor()
        if actor is None:
            return
        access, admin_id = actor
        try:
            async with access.session() as session:
                registration = await register_present_entry(session, key, admin_id)
        except DatasetError as exc:
            ui.notify(str(exc), type="warning")
        except LauncherError as exc:
            logger.error("Cannot register catalog entry %s: %s", key, exc)
            ui.notify(f"Couldn't register {name} ({exc.message})", type="negative")
        else:
            if not registration.added:
                ui.notify(f"{name} is already registered", type="info")
            elif registration.number == 1:
                ui.notify(
                    f"{registration.name} registered. Only admins have access yet.",
                    type="positive",
                )
            else:
                ui.notify(
                    f"Version {registration.number} of {registration.name} added", type="positive"
                )
            await on_changed()
        await catalog.reload()

    def setup(table: ui.table) -> None:
        table.add_slot("body-cell-source", _CATALOG_SOURCE_SLOT)
        table.add_slot("body-cell-status", _CATALOG_STATUS_SLOT)
        table.add_slot("body-cell-actions", _CATALOG_ACTIONS_SLOT)
        table.on("download", download)
        table.on("register", register)

    with ui.dialog() as dialog, ui.card().classes("w-[1100px] max-w-full"):
        render_dialog_title(dialog, "Dataset Catalog").classes("text-h6")
        ui.label(
            "Public reference datasets the launcher downloads into the dataset source. "
            "A finished download is registered with no users granted."
        ).classes("text-sm text-gray-600")
        catalog = PagedTable(
            load,
            columns=_CATALOG_COLUMNS,
            row_key="key",
            search_placeholder=None,
            empty="The catalog lists no datasets.",
            error_message="Couldn't read the catalog. Check server logs.",
            marker="dataset-catalog",
            setup=setup,
            dense=True,
        )
        with ui.row().classes("w-full justify-end mt-2"):
            ui.button("Close", on_click=dialog.close).props("flat")
        refresh = ui.timer(_CATALOG_REFRESH_SECONDS, catalog.reload)

    async def closed(event: object) -> None:
        if not dialog.value:
            refresh.deactivate()
            await on_changed()

    dialog.on_value_change(closed)
    dialog.open()
    await catalog.show_first_page()


async def render_datasets_panel() -> None:
    """Render the admin's Datasets tab."""
    current = await current_admin_settings()
    with ui.row().classes("w-full items-center gap-2 text-sm text-gray-600 mb-2"):
        ui.label(DATASET_ACCESS_LABELS[current.dataset_access])
        ui.link("Change it in Settings", "/admin?tab=Settings").classes("text-cyan-700")
    ui.label(
        "Copy dataset directories into the dataset source outside OpenScientist, "
        "then register each one here. Every version is one directory of the source."
    ).classes("text-sm text-gray-600 mb-2")
    offered = await catalog_offered()

    async def changed() -> None:
        datasets.clear_selection()
        await datasets.reload()

    def on_ticked(
        act: Callable[[_TickedDataset, Reload], Awaitable[None]],
    ) -> Callable[[list[str]], Awaitable[None]]:
        async def run(ticked: list[str]) -> None:
            access = await admin_access()
            if access is None:
                return
            dataset = await _ticked_dataset(access, ticked)
            if dataset is None:
                ui.notify("The dataset was deleted", type="warning")
                await changed()
                return
            await act(dataset, changed)

        return run

    with render_search_actions() as actions:
        ticked_actions = [
            TickedAction(
                "dataset-access",
                "group",
                "primary",
                "Who has access to the ticked dataset",
                on_ticked(
                    lambda dataset, done: _open_grants_dialog(dataset.id, dataset.name, done)
                ),
                unless_one="Tick exactly one dataset to see who has access",
            ),
            TickedAction(
                "add-version",
                "library_add",
                "primary",
                "Add a version to the ticked dataset",
                on_ticked(
                    lambda dataset, done: _open_version_dialog(dataset.id, dataset.name, done)
                ),
                unless_one="Tick exactly one dataset to add a version",
            ),
            TickedAction(
                "edit-dataset",
                "edit",
                "primary",
                "Edit what the agent reads about the ticked dataset",
                on_ticked(lambda dataset, done: _open_edit_dialog(dataset.id, dataset.slug, done)),
                unless_one="Tick exactly one dataset to edit what the agent reads",
            ),
            TickedAction(
                "delete-dataset",
                "delete",
                "negative",
                "Delete the ticked dataset",
                on_ticked(
                    lambda dataset, done: _open_delete_dialog(
                        dataset.id, dataset.name, dataset.slug, done
                    )
                ),
                unless_one="Tick exactly one dataset to delete it",
            ),
        ]
        if offered:
            render_search_action(
                "catalog",
                "travel_explore",
                "primary",
                "Download a public dataset from the catalog",
                lambda: _open_catalog_dialog(datasets.reload),
            )
        render_search_action(
            "open-register",
            "add",
            "primary",
            "Register a directory of the dataset source",
            lambda: _open_register_dialog(datasets.reload),
        )

    async def load_page(search: str, offset: int, limit: int) -> TablePage | None:
        admin_id = await admin_user_id()
        if admin_id is None:
            return None
        rows, total = await dataset_rows(admin_id, search, offset, limit)
        return TablePage(
            [
                {
                    "id": str(row.id),
                    "slug": row.slug,
                    "name": row.name,
                    "description": row.description,
                    "mount": f"/datasets/{row.slug}",
                    "version": row.version,
                    "size": format_size(row.size_bytes),
                    "users": row.users,
                }
                for row in rows
            ],
            total,
        )

    def setup(table: ui.table) -> None:
        table.add_slot("body-cell-name", _NAME_SLOT)
        table.add_slot("body-cell-mount", _MOUNT_SLOT)

    datasets = PagedTable(
        load_page,
        columns=_COLUMNS,
        row_key="id",
        search_placeholder="Search datasets by name, path or description",
        empty="No datasets yet. Register a directory of the dataset source.",
        error_message="Couldn't load the datasets. Check server logs.",
        marker="datasets",
        setup=setup,
        dense=True,
        selection="multiple",
        ticked_actions=ticked_actions,
        beside_search=actions,
    )
    await datasets.show_first_page()
