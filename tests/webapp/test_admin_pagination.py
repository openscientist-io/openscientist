"""The admin tables send the browser one page of rows and fetch every other
page from the database, so a long table never reaches the page whole."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import app, ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, CostRecord, Session, User
from openscientist.webapp_components.components.paged_table import (
    NO_MATCH_MESSAGE,
    PagedTable,
    TablePage,
)
from openscientist.webapp_components.pages import billing
from openscientist.webapp_components.pages.admin import render_users_panel
from openscientist.webapp_components.utils.permissions import admin_access
from tests.db_outage import Forwarder


@dataclass(frozen=True)
class _Admin:
    id: UUID
    token: str


@pytest_asyncio.fixture
async def admin(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Admin]:
    """A signed-in administrator."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"admin-{uuid4().hex}@pages.test", name="Admin", is_approved=True)
        db.add(user)
        await db.flush()
        login, token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([Administrator(user_id=user.id), login])
        await db.commit()
    yield _Admin(user.id, token)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@pytest_asyncio.fixture
async def newest_users(admin: _Admin, test_engine: AsyncEngine) -> AsyncIterator[list[str]]:
    """Thirty users who joined after everyone else, newest first."""
    joined = datetime.now(UTC) + timedelta(days=365)
    users = [
        User(
            email=f"paged-{index:02d}-{uuid4().hex}@pages.test",
            name=f"Paged {index:02d}",
            created_at=joined + timedelta(seconds=index),
        )
        for index in range(30)
    ]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(users)
        await db.commit()
    yield [str(user.id) for user in reversed(users)]
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([user.id for user in users])))
        await db.commit()


@pytest_asyncio.fixture
async def thirty_cost_records(admin: _Admin, test_engine: AsyncEngine) -> AsyncIterator[None]:
    """A ledger of exactly thirty model calls of one dollar each."""
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(CostRecord))
        db.add_all(
            CostRecord(
                operation_type="discovery",
                provider="anthropic",
                model="claude-opus-4-6",
                input_tokens=10,
                output_tokens=2,
                cost_usd=1.0,
            )
            for _ in range(30)
        )
        await db.commit()
    yield
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(CostRecord))
        await db.commit()


async def _eventually(holds: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not holds():
        assert time.monotonic() < deadline, "the table never showed the expected rows"
        await asyncio.sleep(0.02)


def _table(browser: SimulatedBrowser) -> ui.table:
    [table] = browser.find(ui.table).elements
    return table


def _ids(table: ui.table) -> list[str]:
    return [str(row["id"]) for row in table.rows]


@pytest.mark.asyncio
async def test_the_users_table_sends_one_page_and_fetches_the_next_on_request(
    admin: _Admin, newest_users: list[str], test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        others = await db.scalar(select(func.count(User.id)).where(User.id != admin.id))

    async def users_panel() -> None:
        app.storage.user["user_id"] = str(admin.id)
        await render_users_panel()

    async with user_simulation(root=users_panel) as browser:
        browser.http_client.cookies.set("session_token", admin.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        assert _ids(table) == newest_users[:10]
        assert table.pagination["rowsNumber"] == others

        browser.find(ui.table).trigger("request", {"pagination": {"page": 2, "rowsPerPage": 10}})
        await _eventually(lambda: _ids(table) == newest_users[10:20])
        assert table.pagination["page"] == 2
        assert str(admin.id) not in _ids(table)


@pytest.mark.asyncio
async def test_the_cost_ledger_totals_every_record_while_the_table_holds_one_page(
    admin: _Admin, thirty_cost_records: None
) -> None:
    async def cost_section() -> None:
        access = await admin_access()
        assert access is not None
        await billing._render_db_cost_section(access)

    async with user_simulation(root=cost_section) as browser:
        browser.http_client.cookies.set("session_token", admin.token)
        await browser.open("/")
        await browser.should_see("Total cost: $30.0000", retries=50)
        await browser.should_see("Input tokens: 300")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        assert len(table.rows) == 10
        assert table.pagination["rowsNumber"] == 30


def _list_table(
    rows: list[dict[str, Any]], built: list[PagedTable], *, preview: int | None = None
) -> Callable[[], Awaitable[None]]:
    """A page root holding a paged table over ``rows``, which a test may change
    between loads. A row matches a search when its id holds the text."""

    async def load(search: str, offset: int, limit: int) -> TablePage:
        matching = [row for row in rows if search in str(row["id"])]
        return TablePage(matching[offset : offset + limit], len(matching))

    async def root() -> None:
        table = PagedTable(
            load,
            columns=[{"name": "id", "label": "Id", "field": "id"}],
            row_key="id",
            search_placeholder="Search ids",
            empty="Nothing listed",
            error_message="Listing failed",
            preview=preview,
        )
        built.append(table)
        await table.reload()

    return root


@pytest.mark.asyncio
async def test_typing_in_the_search_box_shows_the_first_page_of_matches() -> None:
    rows: list[dict[str, Any]] = [{"id": index} for index in range(120)]
    async with user_simulation(root=_list_table(rows, [])) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        browser.find(ui.table).trigger("request", {"pagination": {"page": 3, "rowsPerPage": 25}})
        await _eventually(lambda: table.pagination["page"] == 3)

        browser.find(ui.input).type(" 7 ")

        matches = [index for index in range(120) if "7" in str(index)]
        await _eventually(lambda: [row["id"] for row in table.rows] == matches)
        assert table.pagination == {"page": 1, "rowsPerPage": 25, "rowsNumber": len(matches)}


@pytest.mark.asyncio
async def test_a_search_without_matches_says_so_and_clearing_it_lists_everything() -> None:
    rows: list[dict[str, Any]] = [{"id": index} for index in range(3)]
    built: list[PagedTable] = []
    async with user_simulation(root=_list_table(rows, built)) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)

        await built[0].search("9")
        await browser.should_see(NO_MATCH_MESSAGE)
        await browser.should_see(kind=ui.input)
        await browser.should_not_see("Nothing listed")
        await browser.should_not_see(kind=ui.table)

        await built[0].search("")
        await browser.should_see(kind=ui.table)
        assert [row["id"] for row in _table(browser).rows] == [0, 1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "shown"), [(0, 10), (100_000, 10), (True, 10), ("50", 10), (50, 50)]
)
async def test_a_page_size_the_table_does_not_offer_keeps_the_current_one(
    requested: object, shown: int
) -> None:
    """Quasar offers "All" as 0, and a crafted event can ask for any size, so
    only the offered sizes are honoured."""
    rows: list[dict[str, Any]] = [{"id": index} for index in range(120)]
    async with user_simulation(root=_list_table(rows, [])) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        browser.find(ui.table).trigger(
            "request", {"pagination": {"page": 2, "rowsPerPage": requested}}
        )
        await _eventually(lambda: table.pagination["page"] == 2)
        assert [row["id"] for row in table.rows] == list(range(shown, 2 * shown))


@pytest.mark.asyncio
async def test_the_pagination_quasar_emits_on_mount_keeps_the_loaded_count() -> None:
    """A table mounted after its first page loaded emits its initial, empty
    pagination, which must not reset the shown row count."""
    rows: list[dict[str, Any]] = [{"id": index} for index in range(3)]
    async with user_simulation(root=_list_table(rows, [])) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        await _eventually(lambda: table.pagination["rowsNumber"] == 3)

        browser.find(ui.table).trigger(
            "update:pagination",
            {"sortBy": None, "descending": False, "page": 1, "rowsPerPage": 10, "rowsNumber": 0},
        )

        assert table.pagination == {"page": 1, "rowsPerPage": 10, "rowsNumber": 3}


@pytest.mark.asyncio
async def test_the_pagination_shows_only_while_the_rows_overflow_the_smallest_page() -> None:
    rows: list[dict[str, Any]] = [{"id": index} for index in range(10)]
    built: list[PagedTable] = []
    async with user_simulation(root=_list_table(rows, built)) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        await _eventually(lambda: table.pagination["rowsNumber"] == 10)
        assert table.props["hide-pagination"] is True

        rows.append({"id": 10})
        await built[0].reload()
        assert table.pagination["rowsNumber"] == 11
        assert table.props["hide-pagination"] is False

        await built[0].search("1")
        assert table.pagination["rowsNumber"] == 2
        assert table.props["hide-pagination"] is True


@pytest.mark.asyncio
async def test_a_previewed_table_shows_its_first_rows_and_the_rest_on_request() -> None:
    rows: list[dict[str, Any]] = [{"id": index} for index in range(9)]
    async with user_simulation(root=_list_table(rows, [], preview=6)) as browser:
        await browser.open("/")
        await browser.should_see("Show 3 more", retries=50)
        table = _table(browser)
        assert [row["id"] for row in table.rows] == list(range(6))
        assert table.props["hide-pagination"] is True

        browser.find("Show 3 more").click()
        await browser.should_see("Show less")
        assert [row["id"] for row in table.rows] == list(range(9))
        assert table.props["hide-pagination"] is True

        browser.find("Show less").click()
        await browser.should_see("Show 3 more")
        assert [row["id"] for row in table.rows] == list(range(6))


@pytest.mark.asyncio
async def test_a_previewed_table_whose_rows_fit_offers_no_more() -> None:
    rows: list[dict[str, Any]] = [{"id": index} for index in range(6)]
    async with user_simulation(root=_list_table(rows, [], preview=6)) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        await _eventually(lambda: len(table.rows) == 6)
        await browser.should_not_see("more")
        await browser.should_not_see("Show less")


@pytest.mark.asyncio
async def test_a_page_emptied_under_the_admin_shows_the_new_last_page() -> None:
    rows: list[dict[str, Any]] = [{"id": index} for index in range(30)]
    built: list[PagedTable] = []
    async with user_simulation(root=_list_table(rows, built)) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        table = _table(browser)
        browser.find(ui.table).trigger("request", {"pagination": {"page": 2, "rowsPerPage": 25}})
        await _eventually(lambda: table.pagination["page"] == 2)

        del rows[25:]
        await built[0].reload()

        assert table.pagination == {"page": 1, "rowsPerPage": 25, "rowsNumber": 25}
        assert [row["id"] for row in table.rows] == list(range(25))


@pytest.mark.asyncio
async def test_rows_arriving_after_the_empty_state_bring_the_table_back() -> None:
    rows: list[dict[str, Any]] = []
    built: list[PagedTable] = []
    async with user_simulation(root=_list_table(rows, built)) as browser:
        await browser.open("/")
        await browser.should_see("Nothing listed", retries=50)
        await browser.should_not_see(kind=ui.table)

        rows.append({"id": 1})
        await built[0].reload()

        await browser.should_see(kind=ui.table)
        await browser.should_not_see("Nothing listed")
        assert _table(browser).rows == [{"id": 1}]


@pytest.mark.asyncio
async def test_the_search_box_shows_only_while_there_are_rows_to_search() -> None:
    rows: list[dict[str, Any]] = []
    built: list[PagedTable] = []
    async with user_simulation(root=_list_table(rows, built)) as browser:
        await browser.open("/")
        await browser.should_see("Nothing listed", retries=50)
        await browser.should_not_see(kind=ui.input)

        rows.append({"id": 1})
        await built[0].reload()
        await browser.should_see(kind=ui.input)

        rows.clear()
        await built[0].reload()
        await browser.should_not_see(kind=ui.input)


@pytest.mark.asyncio
async def test_rows_going_away_during_a_search_hide_the_box_and_say_the_list_is_empty() -> None:
    rows: list[dict[str, Any]] = [{"id": 1}]
    built: list[PagedTable] = []
    async with user_simulation(root=_list_table(rows, built)) as browser:
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        await built[0].search("9")
        await browser.should_see(NO_MATCH_MESSAGE)

        rows.clear()
        await built[0].reload()

        await browser.should_see("Nothing listed")
        await browser.should_not_see(NO_MATCH_MESSAGE)
        await browser.should_not_see(kind=ui.input)


@pytest.mark.asyncio
async def test_a_failing_load_shows_the_error_in_place_of_the_table() -> None:
    async def load(search: str, offset: int, limit: int) -> TablePage:
        raise RuntimeError("database gone")

    async def root() -> None:
        table = PagedTable(
            load,
            columns=[{"name": "id", "label": "Id", "field": "id"}],
            search_placeholder="Search ids",
            row_key="id",
            empty="Nothing listed",
            error_message="Listing failed",
        )
        await table.reload()

    async with user_simulation(root=root) as browser:
        await browser.open("/")
        await browser.should_see("Listing failed", retries=50)
        await browser.should_not_see(kind=ui.table)
