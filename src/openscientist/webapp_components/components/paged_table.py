"""A table that holds one page of rows and fetches every page from the database,
so a long list never reaches the browser whole, with the search box above it."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

from nicegui import ui
from nicegui.events import GenericEventArguments

from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    CountedAction,
    render_empty_state,
    render_field_row,
    render_table_search,
)

logger = logging.getLogger(__name__)

ROWS_PER_PAGE_OPTIONS = (10, 25, 50, 100)
"""The page sizes every table offers, the first one shown."""

NO_MATCH_MESSAGE = "Nothing matches this search."


@dataclass(frozen=True)
class TablePage:
    """The rows of one page and the number of rows across every page.
    ``unsearched_total`` is the number of rows no search narrows, when the
    load counted it anyway, which spares a second load after a search that
    matches nothing."""

    rows: list[dict[str, Any]]
    total: int
    unsearched_total: int | None = None


@dataclass(frozen=True)
class TableSort:
    """The column a table is ordered by, and whether the largest value comes first."""

    column: str
    descending: bool = False


PageLoader = Callable[[str, int, int], Awaitable[TablePage | None]]
"""Loads the rows matching the search text, the empty string matching every
row, from the page starting at the offset and holding at most the limit of
rows, in the order ``PagedTable.sort`` names, or None when the admin's access
ended."""


def list_page(rows: Sequence[dict[str, Any]], offset: int, limit: int) -> TablePage:
    """The page of ``rows``, a list already in memory, starting at the offset."""
    return TablePage(list(rows[offset : offset + limit]), len(rows))


def page_count(total: int, page_size: int) -> int:
    """The number of pages ``total`` rows fill, at least one."""
    return max(1, -(-total // page_size))


def requested_page(pagination: object) -> int:
    """The page a Quasar ``request`` event's pagination asks for, the first
    when it names none."""
    page = pagination.get("page") if isinstance(pagination, dict) else None
    if isinstance(page, int) and not isinstance(page, bool) and page >= 1:
        return page
    return 1


def _requested_sort(
    pagination: object, current: TableSort | None, sortable: Collection[str]
) -> TableSort | None:
    if current is None or not isinstance(pagination, dict):
        return current
    column = pagination.get("sortBy")
    if column not in sortable:
        return current
    return TableSort(str(column), bool(pagination.get("descending")))


def requested_rows_per_page(pagination: object, current: int) -> int:
    """The page size a Quasar ``request`` event's pagination asks for when it
    is one of ``ROWS_PER_PAGE_OPTIONS``, otherwise ``current``."""
    rows_per_page = pagination.get("rowsPerPage") if isinstance(pagination, dict) else None
    if (
        isinstance(rows_per_page, int)
        and not isinstance(rows_per_page, bool)
        and rows_per_page in ROWS_PER_PAGE_OPTIONS
    ):
        return rows_per_page
    return current


_HIDDEN_BELOW = {
    "phone": "",
    "tablet": "max-md:hidden",
    "laptop": "max-lg:hidden",
    "desktop": "max-xl:hidden",
}


def shown_from(
    screen: Literal["phone", "tablet", "laptop", "desktop"], *, wraps: bool = False
) -> dict[str, str]:
    """The part of a column's definition that shows it from ``screen`` on, a
    tablet starting at 768px, a laptop at 1024px and a desktop at 1280px.

    With ``wraps`` long text breaks into lines instead of widening the table."""
    hidden = _HIDDEN_BELOW[screen]
    return {
        "classes": f"{hidden} whitespace-normal wrap-anywhere".strip() if wraps else hidden,
        "headerClasses": hidden,
    }


EmptyState = str | Callable[[], None]
"""The message shown, or the renderer of what is shown, while a table has no rows at all."""


class TickedAction(CountedAction):
    """A button acting on the ticked rows of the ``PagedTable`` it is given to
    as one of its ``ticked_actions``.

    ``on_click`` hears the keys of the ticked rows ``applies`` accepts, which
    are the rows the badge counts. The browser chose those keys, so the action
    checks the caller's rights on each. An action with ``unless_one`` takes a
    single row and is otherwise disabled with that text as its tooltip. With
    ``always_enabled`` it also runs, on no key, while no row is ticked."""

    def __init__(
        self,
        marker: str,
        icon: str,
        color: str,
        tooltip: str,
        on_click: Callable[[list[str]], Awaitable[None] | None],
        *,
        applies: Callable[[Mapping[str, object]], bool] | None = None,
        unless_one: str | None = None,
        always_enabled: bool = False,
    ) -> None:
        super().__init__(marker, icon, color, tooltip, lambda: on_click(list(self._keys)))
        self._name = tooltip
        self._applies = applies
        self._unless_one = unless_one
        self._always_enabled = always_enabled
        self.show_ticked({})

    def show_ticked(self, rows: Mapping[str, Mapping[str, object]]) -> None:
        """Act on ``rows``, the ticked rows by key, from now on."""
        self._keys = [
            key for key, row in rows.items() if self._applies is None or self._applies(row)
        ]
        if self._unless_one is not None:
            if len(self._keys) != 1:
                self._keys = []
            self.rename(self._name if self._keys else self._unless_one)
        self.show(len(self._keys), always_enabled=self._always_enabled and not rows)


@dataclass
class _Preview:
    size: int
    toggle: ui.button
    collapsed: bool = True


def _add_selection_slots(table: ui.table, name_field: str) -> None:
    """Quasar's own tick boxes, with a name for screen readers."""
    checkbox = """
        <q-checkbox :dense="props.dense" :color="props.color" :model-value="props.selected"
            @update:model-value="value => props.selected = value" :aria-label="{name}" />
    """
    table.add_slot("header-selection", checkbox.format(name="'Select every row on this page'"))
    table.add_slot("body-selection", checkbox.format(name=f"'Select ' + props.row.{name_field}"))


class PagedTable:
    """A ``ui.table`` showing the page ``load`` returns for the text in the
    search box above it.

    The table exists from the start in its loading state, so a page that loads
    it later, from a timer, is sent at once. While there are no rows at all
    ``empty`` takes its place, and while a search matches none the no match
    message does. A failed load keeps the rows already shown under an error
    banner until the next load succeeds, and only the latest load started
    shows its rows, so a slow refresh never overwrites a later page turn or
    search. A load that changes nothing sends nothing to the browser.

    Without ``search_placeholder`` there is no search box, and ``load`` always
    hears the empty string. ``marker`` marks the table, its search box with
    ``-search``, its empty state with ``-empty`` and its error banner with
    ``-load-error`` appended.
    ``setup`` adds the slots and event handlers to the table.

    With ``selection`` the ticked rows stay ticked across pages and loads, each
    tick box named after the row's ``row_name`` field, by default the first
    column's, and ``ticked_actions`` hear every change of them. ``existing``
    returns which of the given keys still exist, so a ticked row that went away
    while another page was shown no longer counts. ``beside_search``
    moves next to the search box. With ``sort`` the table starts in that
    order, and a click on the header of a column marked ``sortable`` reorders
    every page by it. The search box starts with the text ``search``, and
    ``on_search`` hears every later one. With ``preview`` the table shows only
    its first ``preview`` rows, with a button that shows the others and one that
    shows only the first again."""

    def __init__(
        self,
        load: PageLoader,
        *,
        columns: list[dict[str, Any]],
        row_key: str,
        search_placeholder: str | None,
        empty: EmptyState,
        error_message: str,
        marker: str | None = None,
        setup: Callable[[ui.table], None] | None = None,
        dense: bool = False,
        selection: Literal["single", "multiple"] | None = None,
        row_name: str | None = None,
        ticked_actions: Sequence[TickedAction] = (),
        existing: Callable[[list[str]], Awaitable[Collection[str]]] | None = None,
        beside_search: ui.element | None = None,
        sort: TableSort | None = None,
        search: str = "",
        on_search: Callable[[str], None] | None = None,
        preview: int | None = None,
    ) -> None:
        self._load = load
        self._on_search = on_search
        self._row_key = row_key
        self._ticked_actions = ticked_actions
        self._existing = existing
        self._sort = sort
        self._sortable = {column["name"] for column in columns if column.get("sortable")}
        self._page = 1
        self._total = 0
        self._rows_per_page = ROWS_PER_PAGE_OPTIONS[0] if preview is None else preview
        self._search = search.strip()
        self._loads = 0
        self._search_box: ui.input | None = None
        if search_placeholder is not None and beside_search is None:
            self._search_box = render_table_search(
                search_placeholder, on_search=self.search, value=self._search
            )
        elif search_placeholder is not None and beside_search is not None:
            with render_field_row() as search_row:
                self._search_box = render_table_search(
                    search_placeholder, on_search=self.search, value=self._search
                )
            beside_search.move(search_row)
        self._error_message = error_message
        self._filled: set[int] = set()
        self._error = self._placeholder()
        self._table = ui.table(
            columns=columns,
            rows=[],
            row_key=row_key,
            pagination=self._pagination(1, 0),
        ).classes("w-full max-md:[&_td]:px-2 max-md:[&_th]:px-2 max-md:[&_th]:whitespace-normal")
        self._table.props(f':rows-per-page-options="{list(ROWS_PER_PAGE_OPTIONS)}"')
        self._table.props("loading")
        if sort is not None:
            self._table.props("binary-state-sort")
        if dense:
            self._table.props("dense")
        if selection is not None:
            self._table.set_selection(selection)
            self._table.on_select(self._show_ticked)
            _add_selection_slots(self._table, row_name or columns[0]["field"])
        if setup is not None:
            setup(self._table)
        self._table.on("request", self._on_request, args=["pagination"])
        self._table.on_pagination_change(self._restore_pagination)
        self._preview: _Preview | None = None
        if preview is not None:
            toggle = ui.button().props("flat dense no-caps")
            toggle.set_visibility(False)
            self._preview = _Preview(preview, toggle)
            toggle.on_click(partial(self._toggle_preview, self._preview))
        self._render_empty = partial(render_empty_state, empty) if isinstance(empty, str) else empty
        self._empty = self._placeholder()
        self._no_match = self._placeholder()
        if marker is not None:
            self._table.mark(marker)
            if self._search_box is not None:
                self._search_box.mark(f"{marker}-search")
            self._empty.mark(f"{marker}-empty")
            self._error.mark(f"{marker}-load-error")

    async def search(self, text: str) -> None:
        """Show the first page of the rows matching ``text``."""
        self._search = text.strip()
        if self._on_search is not None:
            self._on_search(self._search)
        await self.show_first_page()

    async def show_first_page(self) -> None:
        """Show the first page, as after a new search."""
        await self._show(1, self._rows_per_page)

    async def reload(self) -> None:
        """Show the current page again, or the last one when rows went away under it."""
        await self._show(self._page, self._rows_per_page)

    async def reorder(self, sort: TableSort) -> None:
        """Show the first page in the order ``sort``."""
        self._sort = sort
        await self.show_first_page()

    @property
    def sort(self) -> TableSort | None:
        """The order the rows are shown in."""
        return self._sort

    @property
    def table(self) -> ui.table:
        """The table, for a caller that changes its columns between loads."""
        return self._table

    @property
    def search_text(self) -> str:
        """The text the rows are searched for, the empty string matching every row."""
        return self._search

    @property
    def selected(self) -> list[dict[str, object]]:
        """The ticked rows, from every page shown since the last clear."""
        return list(self._table.selected)

    def clear_selection(self) -> None:
        """Untick every row."""
        self._table.selected = []
        self._show_ticked()

    def _key(self, row: Mapping[str, object]) -> str:
        return str(row[self._row_key])

    def _show_ticked(self) -> None:
        ticked = {self._key(row): row for row in self._table.selected}
        for action in self._ticked_actions:
            action.show_ticked(ticked)

    async def _gone(self, rows: Sequence[dict[str, Any]]) -> set[str]:
        """The keys of the ticked rows that no longer exist, given the ``rows``
        of the page just loaded."""
        away = {self._key(row) for row in self._table.selected} - {self._key(row) for row in rows}
        if self._existing is None or not away:
            return set()
        return away - set(await self._existing(list(away)))

    def _refresh_ticked(self, rows: Sequence[dict[str, Any]], gone: Collection[str]) -> None:
        """Take the ticked rows' state from the loaded ``rows`` and untick those ``gone``."""
        loaded = {self._key(row): row for row in rows}
        ticked = [
            loaded.get(self._key(row), row)
            for row in self._table.selected
            if self._key(row) not in gone
        ]
        if ticked != self._table.selected:
            self._table.selected = ticked
            self._show_ticked()

    async def _toggle_preview(self, preview: _Preview) -> None:
        preview.collapsed = not preview.collapsed
        self._rows_per_page = preview.size if preview.collapsed else ROWS_PER_PAGE_OPTIONS[-1]
        await self.show_first_page()

    def _restore_pagination(self) -> None:
        """Put back the loaded page over the initial pagination Quasar emits on mount."""
        pagination = self._pagination(self._page, self._total)
        if pagination != self._table.pagination:
            self._table.pagination = pagination

    async def _on_request(self, event: GenericEventArguments) -> None:
        pagination = event.args.get("pagination") if isinstance(event.args, dict) else None
        page = requested_page(pagination)
        sort = _requested_sort(pagination, self._sort, self._sortable)
        if sort != self._sort:
            self._sort = sort
            page = 1
        await self._show(
            page,
            requested_rows_per_page(pagination, self._rows_per_page),
        )

    async def _show(self, page: int, rows_per_page: int) -> None:
        self._loads += 1
        load = self._loads
        search = self._search
        try:
            loaded = await self._load(search, (page - 1) * rows_per_page, rows_per_page)
            if loaded is not None and not loaded.rows and loaded.total > 0:
                page = page_count(loaded.total, rows_per_page)
                loaded = await self._load(search, (page - 1) * rows_per_page, rows_per_page)
            unfiltered = loaded
            if (
                loaded is not None
                and loaded.total == 0
                and search
                and loaded.unsearched_total is None
            ):
                unfiltered = await self._load("", 0, 1)
            gone = set() if loaded is None else await self._gone(loaded.rows)
        except Exception:
            logger.exception("Error loading a page of the %s table", self._table.row_key)
            if load == self._loads:
                self._show_error()
            return
        if load != self._loads:
            return
        if loaded is None or unfiltered is None:
            self._table.props(remove="loading")
            self._table.set_visibility(bool(self._table.rows))
            return
        self._page, self._rows_per_page, self._total = page, rows_per_page, loaded.total
        if loaded.rows != self._table.rows:
            self._table.rows = loaded.rows
        self._refresh_ticked(loaded.rows, gone)
        pagination = self._pagination(page, loaded.total)
        if pagination != self._table.pagination:
            self._table.pagination = pagination
        # The page controls only clutter a table whose rows fit the smallest page.
        if self._preview is None:
            fits = loaded.total <= ROWS_PER_PAGE_OPTIONS[0]
        else:
            fits = self._preview.collapsed or loaded.total <= self._rows_per_page
            hidden = loaded.total - self._preview.size
            self._preview.toggle.set_text(
                f"Show {hidden} more" if self._preview.collapsed else "Show less"
            )
            self._preview.toggle.set_visibility(hidden > 0)
        if self._table.props["hide-pagination"] != fits:
            self._table.props["hide-pagination"] = fits
        self._table.props(remove="loading")
        any_rows = (
            unfiltered.total if unfiltered.unsearched_total is None else unfiltered.unsearched_total
        ) > 0
        self._table.set_visibility(loaded.total > 0)
        if self._search_box is not None:
            self._search_box.set_visibility(any_rows)
        self._reveal(self._empty, not any_rows, self._render_empty)
        self._reveal(self._no_match, any_rows and loaded.total == 0, self._render_no_match)
        self._reveal(self._error, False, self._render_error)

    def _show_error(self) -> None:
        shown = bool(self._table.rows)
        self._table.props(remove="loading")
        self._table.set_visibility(shown)
        if self._search_box is not None:
            self._search_box.set_visibility(shown or bool(self._search))
        self._reveal(self._empty, False, self._render_empty)
        self._reveal(self._no_match, False, self._render_no_match)
        self._reveal(self._error, True, self._render_error)

    def _reveal(self, placeholder: ui.column, visible: bool, render: Callable[[], None]) -> None:
        """Show or hide ``placeholder``, filling it with ``render`` the first time it shows."""
        if visible and id(placeholder) not in self._filled:
            self._filled.add(id(placeholder))
            with placeholder:
                render()
        placeholder.set_visibility(visible)

    @staticmethod
    def _placeholder() -> ui.column:
        placeholder = ui.column().classes("w-full")
        placeholder.set_visibility(False)
        return placeholder

    @staticmethod
    def _render_no_match() -> None:
        render_empty_state(NO_MATCH_MESSAGE)

    def _render_error(self) -> None:
        render_alert_banner(title="Error", message=self._error_message, severity="error")

    def _pagination(self, page: int, total: int) -> dict[str, object]:
        pagination: dict[str, object] = {
            "page": page,
            "rowsPerPage": self._rows_per_page,
            "rowsNumber": total,
        }
        if self._sort is not None:
            pagination |= {"sortBy": self._sort.column, "descending": self._sort.descending}
        return pagination
