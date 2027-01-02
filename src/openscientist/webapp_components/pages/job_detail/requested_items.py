"""What the research question asks for, under the question on the job page,
and the dialog in which the owner or an edit share changes it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from nicegui import ui

from openscientist.job.repository import get_job, set_requested_items
from openscientist.requested_items import LABEL_MAX_LENGTH, RequestedItem
from openscientist.webapp_components.components.common import (
    name_icon_button,
    render_dialog_actions,
    render_field_row,
)
from openscientist.webapp_components.components.dialogs import render_dialog_title

_KIND_NAMES = {"deliverable": "Deliverable", "test": "Test"}


@dataclass
class _Draft:
    kind: str
    label: str


def render_requested_items(
    job_id: str,
    user_id: str,
    items: Sequence[RequestedItem],
    *,
    can_change: bool,
    report_written: bool,
    ended: bool,
) -> None:
    """The items in the order asked, each with its kind, and for an owner or an
    edit share the button that changes them."""
    if not items and not can_change:
        return
    with ui.row().classes("w-full items-center gap-1 mt-3"):
        ui.label("Asked for").classes("text-xs font-bold text-gray-600")
        if can_change:
            open_editor = _editor(job_id, user_id, report_written=report_written)
            edit = ui.button(icon="edit", on_click=open_editor).props("flat round dense size=sm")
            name_icon_button(edit, "Change what the question asks for")
    if not items:
        ui.label(
            "Nothing recorded, so the report treats the question as a test."
            if ended
            else "Nothing recorded yet."
        ).classes("text-sm text-gray-500 italic").mark("requested-none")
        return
    with ui.element("ol").classes("list-decimal pl-6"):
        for item in items:
            with ui.element("li").mark("requested-item"):
                ui.label(item.label).classes("inline wrap-anywhere")
                ui.badge(_KIND_NAMES[item.kind], color="grey-8").props("outline").classes(
                    "ml-2 text-xs"
                )


async def _held(job_id: str, user_id: str) -> list[RequestedItem] | None:
    """The items the job holds now, ``None`` when nothing is recorded."""
    job = await get_job(job_id, UUID(user_id))
    if job is None or job.requested_items is None:
        return None
    return [RequestedItem.model_validate(item) for item in job.requested_items]


def _editor(job_id: str, user_id: str, *, report_written: bool) -> Callable[[], Awaitable[None]]:
    """Build the dialog, returning what opens it with the items the job holds."""
    drafts: list[_Draft] = []
    opened: list[RequestedItem] | None = None

    async def open_with_held() -> None:
        nonlocal opened
        opened = await _held(job_id, user_id)
        drafts[:] = [_Draft(item.kind, item.label) for item in opened or ()]
        rows.refresh()
        dialog.open()

    @ui.refreshable
    def rows() -> None:
        for index, draft in enumerate(drafts):
            _render_row(drafts, index, draft, rows.refresh)

    def add() -> None:
        drafts.append(_Draft("deliverable", ""))
        rows.refresh()

    async def save() -> None:
        items = [
            RequestedItem.model_validate({"kind": draft.kind, "label": draft.label.strip()})
            for draft in drafts
            if draft.label.strip()
        ]
        if not items:
            ui.notify("Name at least one thing the question asks for.", type="warning")
            return
        if not await set_requested_items(job_id, UUID(user_id), items, replacing=opened):
            if await _held(job_id, user_id) == opened:
                ui.notify("Only the owner and edit shares can change this.", type="negative")
                return
            ui.notify(
                "Not saved, because the items changed since the dialog opened. "
                "The page now shows them.",
                type="warning",
            )
            dialog.close()
            ui.navigate.reload()
            return
        ui.notify(
            "Saved. The next report regeneration uses it." if report_written else "Saved.",
            type="positive",
        )
        dialog.close()
        ui.navigate.reload()

    with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl"):
        render_dialog_title(dialog, "What the question asks for").classes("text-lg font-bold")
        ui.label(
            "The report opens with these in this order. A test gets its verdict in its section."
        ).classes("text-sm text-gray-600")
        rows()
        ui.button("Add item", icon="add", on_click=add).props("flat")
        render_dialog_actions(on_confirm=save, on_cancel=dialog.close, confirm_label="Save").mark(
            "requested-save"
        )
    return open_with_held


def _render_row(
    drafts: list[_Draft], index: int, draft: _Draft, refresh: Callable[[], object]
) -> None:
    def move(offset: int) -> None:
        drafts.insert(index + offset, drafts.pop(index))
        refresh()

    def remove() -> None:
        del drafts[index]
        refresh()

    with render_field_row().classes("no-wrap"):
        ui.select(
            _KIND_NAMES,
            value=draft.kind,
            label="Kind",
            on_change=lambda event: setattr(draft, "kind", event.value),
        ).props("outlined dense").classes("w-36").mark("requested-kind")
        ui.input(
            "Item",
            value=draft.label,
            on_change=lambda event: setattr(draft, "label", event.value),
        ).props(f"outlined dense maxlength={LABEL_MAX_LENGTH}").classes("flex-grow").mark(
            "requested-label"
        )
        for icon, name, marker, action, shown in (
            ("arrow_upward", "Move up", "requested-up", lambda: move(-1), index > 0),
            (
                "arrow_downward",
                "Move down",
                "requested-down",
                lambda: move(1),
                index < len(drafts) - 1,
            ),
            ("delete", "Remove", "requested-remove", remove, True),
        ):
            button = ui.button(icon=icon, on_click=action).props("flat round dense").mark(marker)
            button.set_enabled(shown)
            name_icon_button(button, name)
