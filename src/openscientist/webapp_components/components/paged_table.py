"""A table that holds one page of rows and fetches every page from the database,
so a long list never reaches the browser whole, with the search box above it."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

from nicegui import ui
from nicegui.events import GenericEventArguments

from openscientist.webapp_components.components.banners import render_alert_banner
from openscientist.webapp_components.components.common import (
    render_empty_state,
    render_field_row,
    render_table_search,
)

logger = logging.getLogger(__name__)

ROWS_PER_PAGE_OPTIONS = (25, 50, 100)

NO_MATCH_MESSAGE = "Nothing matches this search."


@dataclass(frozen=True)
class TablePage:
    """The rows of one page and the number of rows across every page."""

    rows: list[dict[str, Any]]
    total: int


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


def requested_rows_per_page(
    pagination: object, current: int, options: Collection[int] | None = None
) -> int:
    """The page size a Quasar ``request`` event's pagination asks for when it
    is one of ``options``, by default ``ROWS_PER_PAGE_OPTIONS``, otherwise
    ``current``."""
    allowed = ROWS_PER_PAGE_OPTIONS if options is None else options
    rows_per_page = pagination.get("rowsPerPage") if isinstance(pagination, dict) else None
    if (
        isinstance(rows_per_page, int)
        and not isinstance(rows_per_page, bool)
        and rows_per_page in allowed
    ):
        return rows_per_page
    return current


class PagedTable:
    """A ``ui.table`` showing the page ``load`` returns for the text in the
    search box above it, or ``empty_message`` while there are no rows at all.
    ``setup`` adds the slots and event handlers to the table when it is
    created. With ``selection`` the ticked rows stay ticked across pages.
    ``beside_search`` moves next to the search box. With ``sort`` the table
    starts in that order, and a click on the header of a column marked
    ``sortable`` reorders every page by it."""

    def __init__(
        self,
        load: PageLoader,
        *,
        columns: list[dict[str, Any]],
        row_key: str,
        search_placeholder: str,
        empty_message: str,
        error_message: str,
        setup: Callable[[ui.table], None] | None = None,
        dense: bool = False,
        selection: Literal["single", "multiple"] | None = None,
        beside_search: ui.element | None = None,
        sort: TableSort | None = None,
    ) -> None:
        self._load = load
        self._columns = columns
        self._row_key = row_key
        self._empty_message = empty_message
        self._error_message = error_message
        self._setup = setup
        self._dense = dense
        self._selection = selection
        self._sort = sort
        self._sortable = {column["name"] for column in columns if column.get("sortable")}
        self._page = 1
        self._rows_per_page = ROWS_PER_PAGE_OPTIONS[0]
        self._search = ""
        self._table: ui.table | None = None
        self._ticked: list[dict[str, object]] = []
        if beside_search is None:
            self._search_box = render_table_search(search_placeholder, on_search=self.search)
        else:
            with render_field_row() as search_row:
                self._search_box = render_table_search(search_placeholder, on_search=self.search)
            beside_search.move(search_row)
        self._container = ui.column().classes("w-full")

    async def search(self, text: str) -> None:
        """Show the first page of the rows matching ``text``."""
        self._search = text.strip()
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
    def search_text(self) -> str:
        """The text the rows are searched for, the empty string matching every row."""
        return self._search

    @property
    def selected(self) -> list[dict[str, object]]:
        """The ticked rows, from every page shown since the last clear."""
        return list(self._ticked if self._table is None else self._table.selected)

    def clear_selection(self) -> None:
        """Untick every row."""
        self._ticked = []
        if self._table is not None:
            self._table.selected = []

    async def _on_request(self, event: GenericEventArguments) -> None:
        pagination = event.args.get("pagination") if isinstance(event.args, dict) else None
        page = requested_page(pagination)
        sort = _requested_sort(pagination, self._sort, self._sortable)
        if sort != self._sort:
            self._sort = sort
            page = 1
        await self._show(page, requested_rows_per_page(pagination, self._rows_per_page))

    async def _show(self, page: int, rows_per_page: int) -> None:
        try:
            loaded = await self._load(self._search, (page - 1) * rows_per_page, rows_per_page)
            if loaded is not None and not loaded.rows and loaded.total > 0:
                page = page_count(loaded.total, rows_per_page)
                loaded = await self._load(self._search, (page - 1) * rows_per_page, rows_per_page)
            unfiltered = loaded
            if loaded is not None and loaded.total == 0 and self._search:
                unfiltered = await self._load("", 0, 1)
        except Exception:
            logger.exception("Error loading a page of the %s table", self._row_key)
            self._replace(self._render_error)
            return
        if loaded is None or unfiltered is None:
            return
        self._page, self._rows_per_page = page, rows_per_page
        self._search_box.set_visibility(unfiltered.total > 0)
        if loaded.total == 0:
            message = NO_MATCH_MESSAGE if unfiltered.total > 0 else self._empty_message
            self._replace(partial(render_empty_state, message))
            return
        table = self._table or self._create_table()
        table.rows = loaded.rows
        table.pagination = self._pagination(page, loaded.total)

    def _pagination(self, page: int, total: int) -> dict[str, object]:
        pagination: dict[str, object] = {
            "page": page,
            "rowsPerPage": self._rows_per_page,
            "rowsNumber": total,
        }
        if self._sort is not None:
            pagination |= {"sortBy": self._sort.column, "descending": self._sort.descending}
        return pagination

    def _replace(self, render: Callable[[], None]) -> None:
        self._ticked = self.selected
        self._table = None
        self._container.clear()
        with self._container:
            render()

    def _render_error(self) -> None:
        render_alert_banner(title="Error", message=self._error_message, severity="error")

    def _create_table(self) -> ui.table:
        self._container.clear()
        with self._container:
            table = ui.table(
                columns=self._columns,
                rows=[],
                row_key=self._row_key,
                pagination=self._pagination(1, 0),
            ).classes("w-full")
        table.props(f':rows-per-page-options="{list(ROWS_PER_PAGE_OPTIONS)}"')
        if self._sort is not None:
            table.props("binary-state-sort")
        if self._dense:
            table.props("dense")
        if self._selection is not None:
            table.set_selection(self._selection)
            table.selected = self._ticked
        if self._setup is not None:
            self._setup(table)
        table.on("request", self._on_request, args=["pagination"])
        self._table = table
        return table
