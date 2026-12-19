"""The /jobs page built in a real signed-in NiceGUI client, read at the
moment NiceGUI sends it (see ``served_page``)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ElementFilter, ui
from nicegui import json as nicegui_json
from nicegui.client import Client
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, JobShare, Session, User
from openscientist.settings import clear_settings_cache
from openscientist.webapp_components.pages import jobs_list
from openscientist.webapp_components.pages.jobs_list import jobs_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage, WireMessage, drain_outbox, tick_timers
from tests.webapp.test_dialogs_prerendered import _fire_table_event

#: A third of the 3 s ``response_timeout`` after which NiceGUI serves its error page.
_WELL_UNDER_RESPONSE_TIMEOUT = 1.0

_SMALL_PAYLOAD = 200_000

_CROWD = 3000


@pytest_asyncio.fixture
async def jobs_owner(test_engine: AsyncEngine) -> AsyncIterator[dict[str, Any]]:
    """An approved user who owns two jobs, has one shared with them, and holds
    a live session, all committed. A second approved user has no jobs."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"owner-{uuid4().hex}@jobs.test", name="Owner", is_approved=True)
        sharer = User(email=f"sharer-{uuid4().hex}@jobs.test", name="Sharer", is_approved=True)
        newcomer = User(email=f"new-{uuid4().hex}@jobs.test", name="Newcomer", is_approved=True)
        db.add_all([owner, sharer, newcomer])
        await db.flush()
        first = Job(owner_id=owner.id, research_question="First question", status="completed")
        second = Job(owner_id=owner.id, research_question="Second question", status="running")
        theirs = Job(owner_id=sharer.id, research_question="Shared question", status="completed")
        db.add_all([first, second, theirs])
        await db.flush()
        db.add(JobShare(job_id=theirs.id, shared_with_user_id=owner.id, permission_level="view"))
        owner_login, owner_login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        newcomer_login, newcomer_login_token = Session.issue(
            user_id=newcomer.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([owner_login, newcomer_login])
        await db.commit()
    yield {
        "owned": {str(first.id), str(second.id)},
        "shared": {str(theirs.id)},
        "owner_token": owner_login_token,
        "newcomer_token": newcomer_login_token,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id.in_([first.id, second.id, theirs.id])))
        await db.execute(delete(User).where(User.id.in_([owner.id, sharer.id, newcomer.id])))
        await db.commit()


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page hands the job manager only to its delete dialog."""
    monkeypatch.setattr(web_app._state, "job_manager", object())


@pytest.fixture
def configured_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """An Anthropic key, so the page offers starting a job."""
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    clear_settings_cache()
    yield
    clear_settings_cache()


async def _open_jobs_page(served_page: ServedPage, token: str) -> Client:
    """Build /jobs and run the tick that fills its tables once the browser connects."""
    client, _ = await served_page(token, jobs_page, lambda client: None)
    await tick_timers(client, 5.0)
    return client


def _table(client: Client, *, shared: bool) -> ui.table:
    tables = [e for e in client.elements.values() if isinstance(e, ui.table)]
    return next(t for t in tables if any(c["name"] == "owner" for c in t.columns) is shared)


def _marked(client: Client, marker: str) -> ui.element:
    with client:
        return next(iter(ElementFilter(marker=marker)))


def _row_ids(table: ui.table) -> set[str]:
    return {row["job_id"] for row in table.rows}


def _search_box(client: Client, *, shared: bool) -> ui.input:
    placeholder = "Search shared jobs" if shared else "Search your jobs"
    return next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.input) and str(e.props.get("placeholder")).startswith(placeholder)
    )


@pytest_asyncio.fixture
async def pending_token(test_engine: AsyncEngine) -> AsyncIterator[str]:
    """The live session of an account waiting for approval for two days."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        pending = User(
            email=f"pending-{uuid4().hex}@jobs.test",
            name="Pending",
            created_at=datetime.now(UTC) - timedelta(days=2),
        )
        db.add(pending)
        await db.flush()
        login, token = Session.issue(
            user_id=pending.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == pending.id))
        await db.commit()


@pytest.mark.asyncio
async def test_a_pending_account_is_told_how_long_it_has_waited(
    database: Forwarder, pending_token: str, served_page: ServedPage
) -> None:
    client, _ = await served_page(pending_token, jobs_page, lambda client: None)
    labels = [e.text for e in client.elements.values() if isinstance(e, ui.label)]
    assert "Your account is awaiting approval" in labels
    assert "You have been waiting for 2 days." in labels


def _loading_tables(client: Client) -> list[tuple[object, list[dict[str, Any]]]]:
    return [
        (table.props.get("loading"), list(table.rows))
        for table in (_table(client, shared=False), _table(client, shared=True))
    ]


@pytest.mark.asyncio
async def test_the_first_html_holds_loading_tables_which_the_first_tick_fills(
    database: Forwarder,
    jobs_owner: dict[str, Any],
    served_page: ServedPage,
) -> None:
    """NiceGUI sends the page before any job is read, so a slow database
    shows loading tables instead of NiceGUI's error page."""
    client, sent = await served_page(jobs_owner["owner_token"], jobs_page, _loading_tables)
    assert sent == [(True, []), (True, [])]

    await tick_timers(client, 5.0)

    assert _row_ids(_table(client, shared=False)) == jobs_owner["owned"]
    assert _row_ids(_table(client, shared=True)) == jobs_owner["shared"]
    assert _loading_tables(client) == [
        (None, _table(client, shared=False).rows),
        (None, _table(client, shared=True).rows),
    ]
    assert not _marked(client, "owned-jobs-empty").visible
    assert _search_box(client, shared=False).visible
    assert _search_box(client, shared=True).visible


@pytest.mark.asyncio
@pytest.mark.usefixtures("configured_provider")
async def test_a_user_without_jobs_gets_the_empty_state_instead_of_an_empty_table(
    database: Forwarder,
    jobs_owner: dict[str, Any],
    served_page: ServedPage,
) -> None:
    """An approved user with no jobs sees the empty state and its way to start one."""
    client = await _open_jobs_page(served_page, jobs_owner["newcomer_token"])
    owned_empty = _marked(client, "owned-jobs-empty")
    assert owned_empty.visible
    assert not _table(client, shared=False).visible
    assert any(isinstance(e, ui.button) for e in owned_empty.descendants())
    assert _marked(client, "shared-jobs-empty").visible
    assert not _table(client, shared=True).visible
    assert not _search_box(client, shared=False).visible
    assert not _search_box(client, shared=True).visible


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_rows_and_says_so_until_the_next_success(
    database: Forwarder,
    jobs_owner: dict[str, Any],
    served_page: ServedPage,
) -> None:
    client = await _open_jobs_page(served_page, jobs_owner["owner_token"])
    table = _table(client, shared=False)
    error = _marked(client, "owned-jobs-load-error")
    refreshes: list[Callable[[], Awaitable[None]]] = []
    for element in client.elements.values():
        if isinstance(element, ui.timer) and element.interval == 5.0:
            assert element.callback is not None
            refreshes.append(element.callback)
    assert not error.visible

    database.down()
    with client:
        for refresh in refreshes:
            await refresh()
    assert _row_ids(table) == jobs_owner["owned"]
    assert table.visible
    assert error.visible
    assert not _marked(client, "owned-jobs-empty").visible

    database.up()
    with client:
        for refresh in refreshes:
            await refresh()
    assert not error.visible


@pytest.mark.asyncio
async def test_an_unchanged_tick_sends_no_update_messages(
    database: Forwarder,
    jobs_owner: dict[str, Any],
    served_page: ServedPage,
    wire_recorder: list[WireMessage],
) -> None:
    """A 5 s tick whose rows did not change puts no update message on the wire."""
    client = await _open_jobs_page(served_page, jobs_owner["owner_token"])
    refreshes: list[Callable[[], Awaitable[None]]] = []
    for element in client.elements.values():
        if isinstance(element, ui.timer) and element.interval == 5.0:
            assert element.callback is not None
            refreshes.append(element.callback)
    assert len(refreshes) == 2

    client.tab_id = "wire-test-socket"
    await drain_outbox(client)
    first = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
    assert first, "the build's elements never reached the wire"

    wire_recorder.clear()
    with client:
        for refresh in refreshes:
            await refresh()
    await drain_outbox(client)
    sent = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
    assert not sent, f"an unchanged tick sent {sum(m.wire_bytes for m in sent)} wire bytes"


def _long_question(index: int, marker: str) -> str:
    return f"Question {index:04d} " + "lorem ipsum dolor sit amet " * 259 + marker


@pytest_asyncio.fixture
async def crowded_owner(test_engine: AsyncEngine) -> AsyncIterator[dict[str, Any]]:
    """A signed-in user owning ``_CROWD`` jobs with 7 KB questions, job
    ``index`` started ``index`` seconds ago, and every hundredth job holding a
    marker past the first 500 characters of its question."""
    marker = uuid4().hex
    now = datetime.now(UTC)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"crowd-{uuid4().hex}@jobs.test", name="Crowd", is_approved=True)
        db.add(owner)
        await db.flush()
        await db.execute(
            insert(Job),
            [
                {
                    "owner_id": owner.id,
                    "research_question": _long_question(index, marker if index % 100 == 0 else ""),
                    "status": "completed",
                    "created_at": now - timedelta(seconds=index),
                }
                for index in range(_CROWD)
            ],
        )
        login, token = Session.issue(user_id=owner.id, expires_at=now + timedelta(days=1))
        db.add(login)
        await db.commit()
    yield {"token": token, "marker": marker}
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id == owner.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


def _first_html_bytes(client: Client) -> int:
    """The size of the elements NiceGUI writes into the page's first HTML."""
    elements = {id: element._to_dict() for id, element in client.elements.items()}
    return len(nicegui_json.dumps(elements).encode())


def _listed(table: ui.table) -> list[str]:
    return [str(row["question"])[: len("Question 0000")] for row in table.rows]


def _crowd(indexes: range) -> list[str]:
    return [f"Question {index:04d}" for index in indexes]


@pytest.mark.asyncio
async def test_thousands_of_long_jobs_reach_the_browser_one_short_page_at_a_time(
    database: Forwarder,
    crowded_owner: dict[str, Any],
    served_page: ServedPage,
    wire_recorder: list[WireMessage],
) -> None:
    started = time.monotonic()
    client, first_html = await served_page(crowded_owner["token"], jobs_page, _first_html_bytes)
    assert time.monotonic() - started < _WELL_UNDER_RESPONSE_TIMEOUT
    assert first_html < _SMALL_PAYLOAD

    client.tab_id = "wire-test-socket"
    await drain_outbox(client)
    wire_recorder.clear()
    started = time.monotonic()
    await tick_timers(client, 5.0)
    assert time.monotonic() - started < _WELL_UNDER_RESPONSE_TIMEOUT
    await drain_outbox(client)
    assert sum(m.wire_bytes for m in wire_recorder if m.room == client.id) < _SMALL_PAYLOAD

    table = _table(client, shared=False)
    assert _listed(table) == _crowd(range(10))
    assert {len(str(row["question"])) for row in table.rows} == {500}
    assert table.pagination == {"page": 1, "rowsPerPage": 10, "rowsNumber": _CROWD}
    labels = [e.text for e in client.elements.values() if isinstance(e, ui.label)]
    assert f"Total Jobs: {_CROWD}" in labels


async def _until(check: Callable[[], bool]) -> None:
    """Wait for a background handler to make ``check`` true, for at most 5 s."""
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, "the handler never finished"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_page_turn_and_a_search_each_fetch_one_page_from_the_database(
    database: Forwarder,
    crowded_owner: dict[str, Any],
    served_page: ServedPage,
) -> None:
    client = await _open_jobs_page(served_page, crowded_owner["token"])
    table = _table(client, shared=False)

    await _fire_table_event(
        table, "request", {"pagination": {"page": 3, "rowsPerPage": 25}}, client
    )
    assert _listed(table) == _crowd(range(50, 75))
    assert table.pagination == {"page": 3, "rowsPerPage": 25, "rowsNumber": _CROWD}

    await _fire_table_event(table, "request", {"pagination": {"page": 1, "rowsPerPage": 0}}, client)
    assert table.pagination == {"page": 1, "rowsPerPage": 25, "rowsNumber": _CROWD}

    with client:
        _search_box(client, shared=False).value = crowded_owner["marker"]
    await _until(lambda: table.pagination["rowsNumber"] != _CROWD)
    assert _listed(table) == _crowd(range(0, 2500, 100))
    assert table.pagination == {"page": 1, "rowsPerPage": 25, "rowsNumber": _CROWD // 100}

    await tick_timers(client, 5.0)
    assert _listed(table) == _crowd(range(0, 2500, 100))


@pytest.mark.asyncio
async def test_a_page_past_the_last_shows_the_last(
    database: Forwarder,
    crowded_owner: dict[str, Any],
    served_page: ServedPage,
) -> None:
    """A page that jobs deleted elsewhere emptied falls back to the last one left."""
    client = await _open_jobs_page(served_page, crowded_owner["token"])
    table = _table(client, shared=False)

    await _fire_table_event(
        table, "request", {"pagination": {"page": 400, "rowsPerPage": 10}}, client
    )

    assert _listed(table) == _crowd(range(2990, 3000))
    assert table.pagination == {"page": 300, "rowsPerPage": 10, "rowsNumber": _CROWD}


@pytest.mark.asyncio
async def test_the_shared_tab_searches_and_pages_its_own_jobs(
    database: Forwarder, jobs_owner: dict[str, Any], served_page: ServedPage
) -> None:
    client = await _open_jobs_page(served_page, jobs_owner["owner_token"])
    shared = _table(client, shared=True)

    with client:
        _search_box(client, shared=True).value = "no such question"
    await _until(lambda: shared.rows == [])
    await _fire_table_event(
        shared, "request", {"pagination": {"page": 1, "rowsPerPage": 25}}, client
    )
    assert shared.pagination == {"page": 1, "rowsPerPage": 25, "rowsNumber": 0}

    with client:
        _search_box(client, shared=True).value = "Shared question"
    await _until(lambda: bool(shared.rows))
    assert _row_ids(shared) == jobs_owner["shared"]
    assert shared.pagination == {"page": 1, "rowsPerPage": 25, "rowsNumber": 1}


@pytest.mark.asyncio
async def test_a_slow_tick_never_overwrites_a_later_search(
    database: Forwarder,
    jobs_owner: dict[str, Any],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _open_jobs_page(served_page, jobs_owner["owner_token"])
    owned, shared = _table(client, shared=False), _table(client, shared=True)
    release = asyncio.Event()
    held: list[object] = []
    standings = jobs_list._queue_standings

    async def hold_the_tick(*args: Any) -> Any:
        if len(held) < 2:
            held.append(args)
            await release.wait()
        return await standings(*args)

    monkeypatch.setattr(jobs_list, "_queue_standings", hold_the_tick)

    async def tick_in_client(tick: Callable[[], Awaitable[None]]) -> None:
        with client:
            await tick()

    ticks = [e.callback for e in client.elements.values() if isinstance(e, ui.timer)]
    stale = [asyncio.create_task(tick_in_client(tick)) for tick in ticks if tick is not None]
    await _until(lambda: len(held) == 2)

    with client:
        _search_box(client, shared=False).value = "Second question"
        _search_box(client, shared=True).value = "no such question"
    await _until(lambda: len(owned.rows) == 1 and shared.rows == [])
    release.set()
    await asyncio.gather(*stale)

    assert [row["question"] for row in owned.rows] == ["Second question"]
    assert shared.rows == []
