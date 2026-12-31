"""The Datasets tab listing the datasets a user has access to, and each dataset's page."""

from __future__ import annotations

import logging
from uuid import UUID

from nicegui import ui

from openscientist.auth import get_current_user_id, is_current_user_admin, require_auth
from openscientist.datasets import (
    dataset_rows,
    dataset_skill_document,
    dataset_versions,
    dataset_view,
    version_directories,
)
from openscientist.sizes import format_size
from openscientist.webapp_components.components.common import (
    render_code,
    render_error_state,
    render_not_found_state,
    render_page_title,
)
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.components.paged_table import (
    PagedTable,
    TablePage,
    shown_from,
)
from openscientist.webapp_components.utils.permissions import admin_access

logger = logging.getLogger(__name__)

_VERSION_COLUMNS: list[dict[str, object]] = [
    {"name": "number", "label": "Version", "field": "number", "align": "left"},
    {"name": "registered", "label": "Registered", "field": "registered", "align": "left"},
    {"name": "size", "label": "Size", "field": "size", "align": "right"},
    {"name": "files", "label": "Files", "field": "files", "align": "right"},
]

_DIRECTORY_COLUMN: dict[str, object] = {
    "name": "directory",
    "label": "Directory in the source",
    "field": "directory",
    "align": "left",
    **shown_from("tablet", wraps=True),
}

_COLUMNS: list[dict[str, object]] = [
    {
        "name": "name",
        "label": "Name",
        "field": "name",
        "align": "left",
        **shown_from("phone", wraps=True),
    },
    {
        "name": "description",
        "label": "Description",
        "field": "description",
        "align": "left",
        "style": "max-width: 32rem; white-space: normal",
        **shown_from("tablet"),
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
        "name": "mount",
        "label": "Path in jobs",
        "field": "mount",
        "align": "left",
        **shown_from("tablet", wraps=True),
    },
]

_NAME_SLOT = r"""
<q-td :props="props">
  <a :href="'/dataset/' + props.row.slug" class="os-table-link text-cyan-700 font-medium"TARGET>{{ props.value }}</a>
</q-td>
"""

_MOUNT_SLOT = r"""
<q-td :props="props"><code class="text-xs">{{ props.value }}</code></q-td>
"""


def _signed_in_user() -> UUID:
    user_id = get_current_user_id()
    if user_id is None:
        raise RuntimeError("require_auth let a request without a user through")
    return UUID(user_id)


def granted_datasets_table(user_id: UUID, *, new_tab: bool = False) -> PagedTable:
    """The datasets RLS shows ``user_id``, each linking to its page, in a new
    browser tab when ``new_tab``. Unloaded until its first page is shown."""
    name_slot = _NAME_SLOT.replace("TARGET", ' target="_blank" rel="noopener"' if new_tab else "")

    def setup(table: ui.table) -> None:
        table.add_slot("body-cell-name", name_slot)
        table.add_slot("body-cell-mount", _MOUNT_SLOT)

    async def load_page(search: str, offset: int, limit: int) -> TablePage:
        rows, total = await dataset_rows(user_id, search, offset, limit)
        return TablePage(
            [
                {
                    "slug": row.slug,
                    "name": row.name,
                    "description": row.description,
                    "version": row.version,
                    "size": format_size(row.size_bytes),
                    "mount": f"/datasets/{row.slug}",
                }
                for row in rows
            ],
            total,
        )

    return PagedTable(
        load_page,
        columns=_COLUMNS,
        row_key="slug",
        search_placeholder="Search datasets by name, path or description",
        empty="No datasets yet. An admin gives access to datasets.",
        error_message="Couldn't load the datasets. Try again in a moment.",
        marker="datasets",
        setup=setup,
    )


@ui.page("/datasets")
@require_auth
async def datasets_page() -> None:
    """The datasets the signed-in user has access to."""
    ui.page_title("Datasets - OpenScientist")
    render_navigator(active_page="datasets")
    render_page_title("Datasets", visible=True)
    with ui.column().classes("w-full"):
        datasets = granted_datasets_table(_signed_in_user())
    # NiceGUI sends an async page once it returns, so loading here puts the
    # first page into the first HTML.
    await datasets.show_first_page()


@ui.page("/dataset/{slug}")
@require_auth
async def dataset_detail_page(slug: str) -> None:
    """One dataset, its versions and the skill the agent of a job with it reads."""
    render_navigator(active_page="datasets")
    user_id = _signed_in_user()
    try:
        view = await dataset_view(user_id, slug)
    except Exception as exc:
        logger.error("Failed to load dataset %s: %s", slug, exc, exc_info=True)
        render_error_state(
            title="Failed to load dataset",
            message="An unexpected error occurred. Please try again.",
            back_label="Back to Datasets",
            back_url="/datasets",
        )
        return
    if view is None:
        render_not_found_state(
            title="Dataset not found",
            message="It does not exist or you have no access to it.",
            back_label="Back to Datasets",
            back_url="/datasets",
        )
        return

    ui.page_title(f"{view.name} - OpenScientist")
    latest = view.latest
    with ui.row().classes("items-center gap-2 mb-4 text-sm"):
        ui.link("Datasets", "/datasets").classes("text-cyan-600 hover:underline")
        ui.label("/").classes("text-gray-400")
        ui.label(view.name).classes("text-gray-600")

    with (
        ui.card().classes("w-full mb-4"),
        ui.row().classes("w-full items-start justify-between flex-wrap"),
    ):
        with ui.column().classes("w-full sm:w-auto sm:flex-1 min-w-0"):
            render_page_title(view.name, visible=True).classes("mb-2")
            ui.label(view.description).classes("text-gray-600 mb-3")
        with ui.column().classes("gap-2 sm:ml-4"):
            for icon, text in (
                ("tag", f"Version {latest.number}, {latest.registered_at:%Y-%m-%d}"),
                ("folder_open", view.mount_path),
                ("sd_storage", f"{format_size(latest.size_bytes)}, {latest.file_count} files"),
            ):
                with ui.row().classes("items-center gap-2"):
                    ui.icon(icon, size="sm").classes("text-gray-400")
                    ui.label(text).classes("text-sm text-gray-600")

    with ui.card().classes("w-full mb-4"):
        ui.label("Versions").classes("text-subtitle2 font-bold")
        ui.label(
            "Versions never change. New jobs get the latest one, and each job keeps the "
            "version it started with."
        ).classes("text-xs text-gray-600")

        show_directories = is_current_user_admin()

        async def load_versions(_search: str, offset: int, limit: int) -> TablePage:
            rows, total = await dataset_versions(user_id, slug, offset, limit)
            directories: dict[UUID, str] = {}
            if show_directories and rows and (access := await admin_access()) is not None:
                async with access.session() as session:
                    directories = await version_directories(
                        session, [version.id for version in rows]
                    )
            return TablePage(
                [
                    {
                        "number": version.number,
                        "registered": f"{version.registered_at:%Y-%m-%d}",
                        "size": format_size(version.size_bytes),
                        "files": version.file_count,
                        "directory": directories.get(version.id, ""),
                    }
                    for version in rows
                ],
                total,
            )

        versions = PagedTable(
            load_versions,
            columns=[*_VERSION_COLUMNS, _DIRECTORY_COLUMN]
            if show_directories
            else _VERSION_COLUMNS,
            row_key="number",
            search_placeholder=None,
            empty="The dataset is no longer available.",
            error_message="Couldn't load the versions. Check server logs.",
            marker="dataset-versions",
            dense=True,
        )

    with ui.card().classes("w-full"):
        ui.label("What the agent reads").classes("text-subtitle2 font-bold")
        ui.label(
            "Every job that has this dataset gets this skill. The agent sees the description "
            "up front and reads the rest when the question needs it."
        ).classes("text-xs text-gray-600")
        ui.add_css(".os-wrapped-code pre { white-space: pre-wrap; overflow-wrap: anywhere; }")
        render_code(dataset_skill_document(view), language="markdown").classes(
            "w-full os-wrapped-code"
        )
    await versions.show_first_page()
