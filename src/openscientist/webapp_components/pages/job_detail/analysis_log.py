"""Analysis log rendering for the job detail timeline.

Every action is a row of one bordered list, with a tinted type icon, a
one-line description and the time and duration at the right. Arguments,
code and output live in the row's details, collapsed by default with
capped, scrollable blocks, and short single-line output shows in the row
itself.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from nicegui import ui

from openscientist.code_languages import LANGUAGE_LABELS
from openscientist.database.session import thread_safe_user_session
from openscientist.knowledge_state_db import load_iteration_analysis_log
from openscientist.webapp_components.components.common import render_code

#: How much of an action's result the page shows.
RESULT_PREVIEW_CHARS = 2000

#: How many action cards an opened iteration shows at a time.
ACTIONS_PER_BATCH = 50

#: How many action cards one render chunk creates before yielding to the loop.
CARDS_PER_CHUNK = 10

#: Output shorter than this and on one line fits the row without details.
_INLINE_OUTPUT_MAX_CHARS = 160


@dataclass(frozen=True)
class _IterationLog:
    """One iteration's analysis log, read as the page's viewer."""

    job_id: str
    user_id: str
    iteration: int

    async def actions(self, offset: int) -> list[dict[str, Any]]:
        """The batch of actions that starts at ``offset``, oldest first."""
        return await self._read(offset=offset, limit=ACTIONS_PER_BATCH)

    async def searches(self) -> list[dict[str, Any]]:
        """Every literature search of the iteration."""
        return await self._read(action_type="search_pubmed")

    async def _read(self, **selection: Any) -> list[dict[str, Any]]:
        async with thread_safe_user_session(UUID(self.user_id)) as session:
            return await load_iteration_analysis_log(
                session,
                UUID(self.job_id),
                self.iteration,
                output_chars=RESULT_PREVIEW_CHARS,
                **selection,
            )


#: The action types the row's icon knows, as the tool name contains them.
_ACTION_ICONS: tuple[tuple[str, str], ...] = (
    ("execute_code", "code"),
    ("search_pubmed", "search"),
    ("update_knowledge_state", "bolt"),
    ("add_hypothesis", "science"),
    ("update_hypothesis", "science"),
    ("read_document", "description"),
    ("set_status", "info"),
    ("set_job_title", "title"),
    ("save_iteration_summary", "summarize"),
    ("run_phenix_tool", "biotech"),
    ("compare_structures", "compare_arrows"),
    ("parse_alphafold_confidence", "insights"),
)


def _action_icon(action_type: str) -> str:
    for needle, icon in _ACTION_ICONS:
        if needle in action_type:
            return icon
    return "more_horiz"


def _action_tint(action_type: str) -> str:
    if "execute_code" in action_type:
        return "text-blue-600 bg-blue-50"
    if "search_pubmed" in action_type:
        return "text-violet-600 bg-violet-50"
    if "update_knowledge_state" in action_type:
        return "text-green-700 bg-green-50"
    return "text-gray-600 bg-gray-100"


def _action_times(entry: dict[str, Any]) -> tuple[str | None, str | None]:
    """The clock time and the duration, each if known."""
    stamp = entry.get("timestamp")
    duration = entry.get("execution_time")
    return (
        datetime.fromisoformat(stamp).strftime("%H:%M:%S") if isinstance(stamp, str) else None,
        f"{duration:.1f}s" if isinstance(duration, (int, float)) else None,
    )


def _inline_output(entry: dict[str, Any]) -> str | None:
    """The output when it is short and single-line, so it fits the row."""
    output = entry.get("output")
    if output is None:
        return None
    text = str(output)
    if len(text) > _INLINE_OUTPUT_MAX_CHARS or "\n" in text:
        return None
    return text


def _action_fields(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """The action's arguments as names and values."""
    action_type = entry.get("action", "")
    fields: list[tuple[str, Any]] = []

    if "search_pubmed" in action_type:
        fields = [
            ("Query", entry.get("query")),
            ("Papers found", entry.get("results_count")),
        ]
    elif "add_hypothesis" in action_type or "update_hypothesis" in action_type:
        fields = [
            ("Hypothesis", entry.get("hypothesis_id")),
            ("Statement", entry.get("statement")),
            ("Status", entry.get("status")),
            ("Result", entry.get("result_summary")),
        ]
    elif "update_knowledge_state" in action_type:
        fields = [("Finding", entry.get("title")), ("Evidence", entry.get("evidence"))]
    elif "read_document" in action_type:
        fields = [("File", entry.get("file_path"))]
    elif "run_phenix_tool" in action_type:
        fields = [("Tool", entry.get("tool_name"))]
    elif "execute_code" in action_type and entry.get("language") != "python":
        language = str(entry.get("language") or "")
        fields = [("Language", LANGUAGE_LABELS.get(language, language))]

    return [(name, str(value)) for name, value in fields if value not in (None, "")]


def _render_action_header(entry: dict[str, Any], inline: str | None, *, expands: bool) -> None:
    success = entry.get("success", True)
    action_type = entry.get("action", "")
    description = entry.get("description") or action_type or "Unknown"
    clock, duration = _action_times(entry)

    header = ui.element("summary" if expands else "div")
    header.classes("flex items-center gap-2 px-3 py-2")
    if expands:
        header.classes(
            "list-none [&::-webkit-details-marker]:hidden cursor-pointer hover:bg-gray-50 "
            "focus-visible:outline-2 focus-visible:-outline-offset-2"
        )
    with header:
        icon = ui.icon(_action_icon(action_type) if success else "error")
        icon.classes("flex-none rounded p-1 text-base")
        icon.classes(_action_tint(action_type) if success else "text-red-600 bg-red-50")
        with icon:
            ui.tooltip(action_type)
        with ui.element("div").classes("flex-1 min-w-0"):
            if not success:
                ui.label("Failed").classes("sr-only")
            ui.label(str(description)).classes(
                "truncate text-[13px] group-open:whitespace-normal"
            ).mark("action-title")
            if inline is not None:
                ui.label(inline).classes("break-words text-xs").classes(
                    "text-gray-600" if success else "text-red-600"
                ).mark("action-inline-output")
        with ui.element("div").classes("flex flex-none gap-3 text-xs text-gray-500 tabular-nums"):
            if clock:
                ui.label(clock).classes("max-sm:hidden")
            ui.label(duration or "").classes("min-w-8 text-right")
        arrow = ui.icon("expand_more").classes("flex-none text-xl text-gray-500")
        arrow.classes("transition-transform group-open:rotate-180" if expands else "invisible")


def _render_named_code(name: str, content: str, language: str) -> None:
    with ui.element("div").classes("min-w-0"):
        ui.label(name).classes("mb-1 text-xs text-gray-500")
        render_code(content, language=language).classes(
            "w-full m-0 min-h-10 max-h-48 overflow-auto [&_pre]:text-xs"
        )


def _preview(text: object) -> str:
    value = str(text)
    return value[:RESULT_PREVIEW_CHARS] + ("..." if len(value) > RESULT_PREVIEW_CHARS else "")


def _render_action_card(entry: dict[str, Any]) -> None:
    """The action's row, with its details behind an expand when it has any."""
    fields = _action_fields(entry)
    code = entry.get("code") if "execute_code" in entry.get("action", "") else None
    inline = _inline_output(entry)
    output = entry.get("output") if inline is None else None
    failure = [
        (name, entry[key])
        for name, key in (("Error", "error"), ("Traceback", "traceback"))
        if entry.get(key)
    ]
    expands = bool(fields or code or output is not None or failure)

    row = ui.element("details" if expands else "div").classes("group w-full").mark("action-row")
    with row:
        _render_action_header(entry, inline, expands=expands)
        if not expands:
            return
        with ui.element("div").classes("grid gap-3 px-3 pt-1 pb-3 sm:pl-11"):
            if fields:
                with ui.element("div").classes(
                    "grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-xs"
                ):
                    for name, value in fields:
                        ui.label(name).classes("text-gray-500")
                        ui.label(value).classes("break-words")
            if code:
                language = entry.get("language")
                _render_named_code(
                    "Code", str(code), language if isinstance(language, str) else "python"
                )
            if output is not None:
                _render_named_code("Output", _preview(output), "text")
            for name, text in failure:
                _render_named_code(name, _preview(text), "text")


async def _render_action_cards(cards: ui.column, entries: list[dict[str, Any]]) -> None:
    """Render ``entries`` under ``cards`` a few cards at a time, yielding to
    the event loop between chunks so a batch does not hold the loop."""
    for start in range(0, len(entries), CARDS_PER_CHUNK):
        if cards.is_deleted:
            return
        with cards:
            for entry in entries[start : start + CARDS_PER_CHUNK]:
                _render_action_card(entry)
        await asyncio.sleep(0)


@dataclass
class _ActionsState:
    """How many of the iteration's actions the page shows, and the elements
    that offer the rest, so the poll can move the total in place."""

    shown: int = 0
    total: int = 0
    expansion: ui.expansion | None = None
    cards: ui.column | None = None
    button: ui.button | None = None


def _ensure_show_more(state: _ActionsState, log: _IterationLog) -> None:
    """The button that appends the next batch of actions, offered while fewer
    than ``state.total`` are shown."""
    if state.button is not None or state.cards is None or state.expansion is None:
        return
    if state.cards.is_deleted or state.expansion.is_deleted or state.shown >= state.total:
        return

    async def show_more() -> None:
        if state.button is None or not state.button.enabled:
            return
        state.button.disable()
        try:
            batch = await log.actions(state.shown)
        finally:
            if state.button is not None and not state.button.is_deleted:
                state.button.enable()
        if state.cards is None or state.cards.is_deleted:
            return
        state.shown += len(batch)
        await _render_action_cards(state.cards, batch)
        if not batch or state.shown >= state.total:
            state.button.delete()
            state.button = None

    with state.expansion:
        state.button = ui.button("Show more", on_click=show_more).props("flat dense")


async def _render_analysis_log_actions(
    box: ui.column,
    total: int,
    first: list[dict[str, Any]],
    log: _IterationLog,
    state: _ActionsState,
    *,
    direct_access: bool,
) -> None:
    """The iteration's ``total`` actions, ``first`` shown and the rest a
    button press away, with ``state`` tracking both so the poll can move the
    total without rebuilding the shown cards."""
    if not total:
        return
    with box:
        with ui.expansion(f"Actions ({total})", icon="build").classes("w-full") as expansion:
            if not direct_access:
                ui.label(
                    "Action output is shown only to the job's owner and the people it is shared with."
                ).classes("text-sm text-gray-500")
            with ui.column().classes(
                "w-full gap-0 overflow-hidden rounded border border-gray-300 divide-y divide-gray-200"
            ) as cards:
                await _render_action_cards(cards, first)
    state.expansion = expansion
    state.cards = cards
    state.total = total
    state.shown = len(first)
    _ensure_show_more(state, log)
