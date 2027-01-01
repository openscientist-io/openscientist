"""The Users tab opens on the waiting accounts, the longest waiting first,
approves, rejects and exports the ticked ones on the admin's own session."""

from __future__ import annotations

import asyncio
import csv
import io
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import app, ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.admin.approvals import ApprovalWait, PendingSummary
from openscientist.database.models import Administrator, OAuthAccount, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components import paged_table
from openscientist.webapp_components.pages import admin as admin_page
from openscientist.webapp_components.pages.admin import pending_summary_text, render_users_panel
from tests.db_outage import Forwarder


@dataclass(frozen=True)
class PendingWorld:
    """A signed-in admin and three accounts pending for five days, two days and
    an hour, the oldest signed in with Google, the newest with ORCID."""

    token: str
    tag: str
    admin: UUID
    oldest: str
    middle: str
    newest: str


@pytest_asyncio.fixture
async def pending_world(
    database: Forwarder, test_engine: AsyncEngine
) -> AsyncIterator[PendingWorld]:
    tag = uuid4().hex[:12]
    now = datetime.now(UTC)
    admin = User(email=f"admin@{tag}.test", name="Admin", is_approved=True)
    oldest, middle, newest = (
        User(email=f"{name}@{tag}.test", name=name.title(), created_at=now - age)
        for name, age in (
            ("oldest", timedelta(days=5)),
            ("middle", timedelta(days=2)),
            ("newest", timedelta(hours=1)),
        )
    )
    everyone = [admin, oldest, middle, newest]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(everyone)
        await db.flush()
        login, token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all(
            [
                Administrator(user_id=admin.id),
                login,
                *(
                    OAuthAccount(
                        user_id=user.id,
                        provider=provider,
                        provider_user_id=f"{provider}-{tag}",
                        email=user.email,
                        name=user.name,
                    )
                    for user, provider in ((oldest, "google"), (newest, "orcid"))
                ),
            ]
        )
        await db.commit()
    yield PendingWorld(token, tag, admin.id, str(oldest.id), str(middle.id), str(newest.id))
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([u.id for u in everyone])))
        await db.commit()


def _users_tab(world: PendingWorld) -> Callable[[], Awaitable[None]]:
    """The Users tab as the signed-in admin sees it, without their own row."""

    async def users_tab() -> None:
        app.storage.user["user_id"] = str(world.admin)
        await render_users_panel(status="pending")

    return users_tab


def _tick(browser: SimulatedBrowser, row_ids: list[str]) -> None:
    table = browser.find(ui.table).elements.pop()
    ticked = [row for row in table.rows if row["id"] in row_ids]
    browser.find(ui.table).trigger(
        "selection", {"added": True, "rows": ticked, "keys": [row["id"] for row in ticked]}
    )


def _show(browser: SimulatedBrowser, status: str) -> None:
    browser.find(ui.toggle).elements.pop().set_value(status)


async def _open(browser: SimulatedBrowser, world: PendingWorld) -> None:
    browser.http_client.cookies.set("session_token", world.token)
    await browser.open("/")
    await browser.should_see(kind=ui.table, retries=50)
    browser.find(kind=ui.input).type(world.tag)
    await _rows_once(browser, [world.oldest, world.middle, world.newest])


async def _approved_by(test_engine: AsyncEngine, world: PendingWorld) -> dict[UUID, UUID | None]:
    async with AsyncSession(test_engine) as db:
        return dict(
            (
                await db.execute(
                    select(User.id, User.approved_by).where(
                        User.id.in_([UUID(world.oldest), UUID(world.middle), UUID(world.newest)])
                    )
                )
            )
            .tuples()
            .all()
        )


def _row_ids(browser: SimulatedBrowser) -> list[str]:
    return [str(row["id"]) for table in browser.find(ui.table).elements for row in table.rows]


async def _rows_once(browser: SimulatedBrowser, expected: list[str]) -> None:
    """Wait for the table to show exactly ``expected``, as searches and
    reloads update it in place."""
    deadline = time.monotonic() + 5
    while _row_ids(browser) != expected:
        assert time.monotonic() < deadline, f"the table shows {_row_ids(browser)}"
        await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (
            PendingSummary(0, None, ApprovalWait(median=None, approvals=1)),
            "No account is waiting for approval. Too few accounts were approved by an admin "
            "in the last 30 days to tell the usual wait.",
        ),
        (
            PendingSummary(
                1,
                datetime(2100, 1, 1, tzinfo=UTC) - timedelta(days=6),
                ApprovalWait(median=timedelta(hours=30), approvals=4),
            ),
            "1 account is waiting for approval, the longest for 6 days. The 4 accounts "
            "approved by an admin in the last 30 days waited 30 hours at the median.",
        ),
    ],
)
def test_the_summary_names_the_longest_and_the_usual_wait(
    summary: PendingSummary, expected: str
) -> None:
    assert pending_summary_text(summary, datetime(2100, 1, 1, tzinfo=UTC)) == expected


@pytest.mark.asyncio
async def test_a_click_on_a_column_header_orders_every_page_by_it(
    pending_world: PendingWorld,
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)

        def click_header(column: str, descending: bool) -> None:
            browser.find(ui.table).trigger(
                "request",
                {
                    "pagination": {
                        "page": 2,
                        "rowsPerPage": 25,
                        "sortBy": column,
                        "descending": descending,
                    }
                },
            )

        click_header("name", False)
        await _rows_once(browser, [world.middle, world.newest, world.oldest])
        table = browser.find(ui.table).elements.pop()
        assert table.pagination["page"] == 1
        assert table.pagination["sortBy"] == "name"

        click_header("providers", True)
        await _rows_once(browser, [world.newest, world.oldest, world.middle])

        click_header("waiting", False)
        await _rows_once(browser, [world.newest, world.middle, world.oldest])


@pytest.mark.asyncio
async def test_ticked_accounts_are_approved_by_the_admin(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        await browser.should_see("waiting for approval, the longest for")

        approve = browser.find(kind=ui.button, marker="approve-ticked").elements.pop()
        [count] = [child for child in approve.descendants() if isinstance(child, ui.badge)]
        assert not approve.enabled
        assert not count.visible

        _tick(browser, [world.oldest, world.middle])
        assert approve.enabled
        assert (count.text, count.visible) == ("2", True)
        browser.find(marker="approve-ticked").click()
        await browser.should_see("Approved 2 accounts", retries=50)
        await _rows_once(browser, [world.newest])
        assert not approve.enabled
        assert not count.visible

        _show(browser, "approved")
        await _rows_once(browser, [world.middle, world.oldest])

    assert await _approved_by(test_engine, world) == {
        UUID(world.oldest): world.admin,
        UUID(world.middle): world.admin,
        UUID(world.newest): None,
    }


@pytest.mark.asyncio
async def test_ticks_survive_a_search_that_matches_nothing(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _tick(browser, [world.oldest, world.middle])
        search = browser.find(kind=ui.input).elements.pop()

        search.set_value(f"{world.tag}-nobody")
        await browser.should_see("Nothing matches this search.", retries=50)
        approve = browser.find(kind=ui.button, marker="approve-ticked").elements.pop()
        [count] = [child for child in approve.descendants() if isinstance(child, ui.badge)]
        assert approve.enabled
        assert count.text == "2"

        search.set_value(world.tag)
        await browser.should_see(kind=ui.table, retries=50)
        await _rows_once(browser, [world.oldest, world.middle, world.newest])
        browser.find(marker="approve-ticked").click()
        await browser.should_see("Approved 2 accounts", retries=50)

    assert await _approved_by(test_engine, world) == {
        UUID(world.oldest): world.admin,
        UUID(world.middle): world.admin,
        UUID(world.newest): None,
    }


@pytest.mark.asyncio
async def test_ticked_accounts_are_rejected_and_approval_lifts_the_rejection(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _tick(browser, [world.oldest, world.newest])
        browser.find(marker="reject-ticked").click()
        browser.find(kind=ui.button, content="Reject 2 accounts").click()
        await browser.should_see("Rejected 2 accounts", retries=50)
        await _rows_once(browser, [world.middle])

        _show(browser, "rejected")
        await _rows_once(browser, [world.newest, world.oldest])
        _tick(browser, [world.oldest])
        browser.find(marker="approve-ticked").click()
        await browser.should_see("Approved 1 account", retries=50)
        await _rows_once(browser, [world.newest])

    async with AsyncSession(test_engine) as db:
        rejected = set(
            await db.scalars(
                select(User.id).where(
                    User.id.in_([UUID(world.oldest), UUID(world.middle), UUID(world.newest)]),
                    User.rejected_at.is_not(None),
                )
            )
        )
    assert rejected == {UUID(world.newest)}
    assert (await _approved_by(test_engine, world))[UUID(world.oldest)] == world.admin


@pytest.mark.asyncio
async def test_ticked_approvals_are_removed_after_confirmation(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _tick(browser, [world.oldest, world.middle])
        browser.find(marker="approve-ticked").click()
        await browser.should_see("Approved 2 accounts", retries=50)

        _show(browser, "approved")
        await _rows_once(browser, [world.middle, world.oldest])
        _tick(browser, [world.middle])
        browser.find(marker="remove-ticked").click()
        browser.find(kind=ui.button, content="Return 1 account to pending").click()
        await browser.should_see("Removed the approval of 1 account", retries=50)
        await _rows_once(browser, [world.oldest])

    assert (await _approved_by(test_engine, world))[UUID(world.middle)] is None


def _click_row(browser: SimulatedBrowser, event: str, row_id: str) -> None:
    """Click an icon of the row ``row_id`` whose slot emits ``event``."""
    table = browser.find(ui.table).elements.pop()
    [row] = [row for row in table.rows if row["id"] == row_id]
    browser.find(ui.table).trigger(event, row)


def _offered(browser: SimulatedBrowser) -> list[str]:
    """The buttons of the open dialog, in order."""
    [dialog] = [dialog for dialog in browser.find(ui.dialog).elements if dialog.value]
    return [child.text for child in dialog.descendants() if isinstance(child, ui.button)]


@pytest.mark.asyncio
async def test_the_approval_icon_offers_the_changes_its_status_allows(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    """A pending account can be approved or rejected, a rejected one only approved."""
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _click_row(browser, "approval", world.oldest)
        await browser.should_see("This account is waiting for approval.")
        assert _offered(browser) == ["Cancel", "Reject", "Approve"]
        browser.find(kind=ui.button, content="Reject").click()
        await browser.should_see("Rejected 1 account", retries=50)
        await _rows_once(browser, [world.middle, world.newest])

        _show(browser, "rejected")
        await _rows_once(browser, [world.oldest])
        _click_row(browser, "approval", world.oldest)
        await browser.should_see("An admin rejected this account, so it cannot sign in.")
        assert _offered(browser) == ["Cancel", "Approve"]
        browser.find(kind=ui.button, content="Approve").click()
        await browser.should_see("Approved 1 account", retries=50)

    assert (await _approved_by(test_engine, world))[UUID(world.oldest)] == world.admin


@pytest.mark.asyncio
async def test_the_priority_icon_asks_before_changing_the_priority(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _click_row(browser, "prioritise-user", world.middle)
        await browser.should_see('Make "Middle" a priority user?')
        browser.find(kind=ui.button, content="Make priority").click()
        await browser.should_see("User is now a priority user", retries=50)
        assert await _is_priority(test_engine, world.middle) is True

        _click_row(browser, "deprioritise-user", world.middle)
        await browser.should_see('Remove the priority of "Middle"?')
        browser.find(kind=ui.button, content="Remove priority").click()
        await browser.should_see("User is no longer a priority user", retries=50)

    assert await _is_priority(test_engine, world.middle) is False


async def _is_priority(test_engine: AsyncEngine, user_id: str) -> bool | None:
    async with AsyncSession(test_engine) as db:
        priority: bool | None = await db.scalar(
            select(User.is_priority).where(User.id == UUID(user_id))
        )
        return priority


@pytest.mark.asyncio
async def test_deleting_an_account_another_admin_deleted_names_why_nothing_went(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _tick(browser, [world.oldest])
        confirm, field = await _ask_to_delete(browser, "Delete 1 account")
        await _remove(test_engine, world.oldest)
        field.set_value(f"oldest@{world.tag}.test")
        browser.find(kind=ui.button, content=confirm.text).click()
        await browser.should_see("User not found", retries=50)


async def _remove(test_engine: AsyncEngine, user_id: str) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == UUID(user_id)))
        await db.commit()


async def _ask_to_delete(browser: SimulatedBrowser, label: str) -> tuple[ui.button, ui.input]:
    """The button and the field of the question about the ticked accounts."""
    browser.find(marker="delete-ticked").click()
    await browser.should_see(kind=ui.button, content=label, retries=50)
    [button] = browser.find(kind=ui.button, content=label).elements
    [field] = browser.find(kind=ui.input, content="to confirm").elements
    return button, field


def _tick_ids(browser: SimulatedBrowser, *user_ids: str) -> None:
    """Tick ``user_ids``, on the page shown or on another."""
    browser.find(ui.table).trigger(
        "selection",
        {
            "added": True,
            "rows": [{"id": key, "is_approved": False, "is_rejected": False} for key in user_ids],
            "keys": list(user_ids),
        },
    )


def _listed(browser: SimulatedBrowser) -> list[str]:
    return [
        label.text
        for label in sorted(browser.find(ui.item_label).elements, key=lambda label: label.id)
    ]


@pytest.mark.asyncio
async def test_one_account_is_deleted_only_once_its_own_email_is_typed(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    everyone = {UUID(key) for key in (world.oldest, world.middle, world.newest)}
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _tick(browser, [world.oldest])
        confirm, field = await _ask_to_delete(browser, "Delete 1 account")
        assert _listed(browser) == [f"oldest@{world.tag}.test"]
        for wrong in ("", "1", f"middle@{world.tag}.test"):
            field.set_value(wrong)
            assert not confirm.enabled
            # A browser can send the click of a disabled button all the same.
            confirm.enable()
            browser.find(kind=ui.button, content="Delete 1 account").click()
            await asyncio.sleep(0.1)
        assert set(await _approved_by(test_engine, world)) == everyone

        field.set_value(f"  OLDEST@{world.tag}.test ")
        assert confirm.enabled
        browser.find(kind=ui.button, content="Delete 1 account").click()
        await browser.should_see("Deleted 1 account", retries=50)
    assert set(await _approved_by(test_engine, world)) == everyone - {UUID(world.oldest)}


@pytest.mark.asyncio
async def test_several_accounts_are_listed_across_pages_and_deleted_once_counted(
    pending_world: PendingWorld, test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(paged_table, "ROWS_PER_PAGE_OPTIONS", (1,))
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        browser.http_client.cookies.set("session_token", world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        _tick_ids(browser, world.oldest, world.newest, str(uuid4()))
        confirm, field = await _ask_to_delete(browser, "Delete 2 accounts")
        assert _listed(browser) == [f"newest@{world.tag}.test", f"oldest@{world.tag}.test"]
        for wrong in ("", "3", f"oldest@{world.tag}.test"):
            field.set_value(wrong)
            assert not confirm.enabled
        browser.find(kind=ui.button, content="Cancel").click()
        assert len(await _approved_by(test_engine, world)) == 3

    async with user_simulation(root=_users_tab(world)) as browser:
        browser.http_client.cookies.set("session_token", world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        _tick_ids(browser, world.oldest, world.newest)
        confirm, field = await _ask_to_delete(browser, "Delete 2 accounts")
        field.set_value("2")
        assert confirm.enabled
        browser.find(kind=ui.button, content="Delete 2 accounts").click()
        await browser.should_see("Deleted 2 accounts", retries=50)
    assert set(await _approved_by(test_engine, world)) == {UUID(world.middle)}


@pytest.mark.asyncio
async def test_ticked_accounts_that_are_all_gone_ask_nothing_and_leave_the_table(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        _tick(browser, [world.oldest])
        await _remove(test_engine, world.oldest)
        browser.find(marker="delete-ticked").click()
        table = browser.find(ui.table).elements.pop()
        deadline = time.monotonic() + 5
        while world.oldest in {row["id"] for row in [*table.rows, *table.selected]}:
            assert time.monotonic() < deadline, "the account never left the table"
            await asyncio.sleep(0.02)
        await browser.should_not_see("to confirm")


@pytest.mark.asyncio
async def test_an_export_after_losing_admin_rights_is_refused(
    pending_world: PendingWorld, test_engine: AsyncEngine
) -> None:
    world = pending_world
    async with user_simulation(root=_users_tab(world)) as browser:
        await _open(browser, world)
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Administrator).where(Administrator.user_id == world.admin))
            await db.commit()
        browser.find(marker="export-csv").click()
        await browser.should_see(
            "Your admin session is no longer valid. Please refresh the page.", retries=50
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "confirm", "action", "failure"),
    [
        ("approve-ticked", None, "approve_users", "Failed to change the approval."),
        ("export-csv", None, "users_csv", "Failed to export users."),
        ("delete-ticked", None, "_emails_of", "Failed to read the accounts."),
    ],
)
async def test_a_database_outage_during_an_action_tells_the_admin_it_failed(
    pending_world: PendingWorld,
    test_engine: AsyncEngine,
    database: Forwarder,
    monkeypatch: pytest.MonkeyPatch,
    marker: str,
    confirm: str | None,
    action: str,
    failure: str,
) -> None:
    """The database goes down after the admin check passed, as the action starts."""
    world = pending_world
    act = getattr(admin_page, action)

    async def outage_then_act(*args: object) -> object:
        database.down()
        return await act(*args)

    try:
        async with user_simulation(root=_users_tab(world)) as browser:
            await _open(browser, world)
            _tick(browser, [world.oldest])
            monkeypatch.setattr(admin_page, action, outage_then_act)
            browser.find(marker=marker).click()
            if confirm is not None:
                browser.find(kind=ui.button, content=confirm).click()
            await browser.should_see(f"{failure} Check server logs.", retries=50)
    finally:
        database.up()

    assert await _approved_by(test_engine, world) == {
        UUID(world.oldest): None,
        UUID(world.middle): None,
        UUID(world.newest): None,
    }


@pytest.mark.asyncio
async def test_an_outage_between_two_deletions_keeps_the_first_and_reports_the_failure(
    pending_world: PendingWorld,
    test_engine: AsyncEngine,
    database: Forwarder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = pending_world
    delete_user = admin_page.delete_user
    calls = 0

    async def outage_before_second(
        session: AsyncSession, user_id: UUID, job_manager: JobManager
    ) -> tuple[bool, str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            database.down()
        return await delete_user(session, user_id, job_manager)

    try:
        async with user_simulation(root=_users_tab(world)) as browser:
            await _open(browser, world)
            _tick(browser, [world.oldest, world.middle])
            monkeypatch.setattr(admin_page, "delete_user", outage_before_second)
            _, field = await _ask_to_delete(browser, "Delete 2 accounts")
            field.set_value("2")
            browser.find(kind=ui.button, content="Delete 2 accounts").click()
            await browser.should_see("Failed to delete users. Check server logs.", retries=50)
            await browser.should_see("Error loading users", retries=50)
    finally:
        database.up()

    # The accounts go in the order of their emails.
    assert set(await _approved_by(test_engine, world)) == {
        UUID(world.oldest),
        UUID(world.newest),
    }


def _exported_emails(content: bytes) -> list[str]:
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    return [row[1] for row in rows[1:]]


@pytest.mark.asyncio
async def test_the_export_holds_the_ticked_rows_or_else_every_matching_row(
    pending_world: PendingWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ticks the export spans every page of the search, in the table's order."""
    monkeypatch.setattr(paged_table, "ROWS_PER_PAGE_OPTIONS", (1,))
    world = pending_world
    emails = {name: f"{name}@{world.tag}.test" for name in ("oldest", "middle", "newest")}
    async with user_simulation(root=_users_tab(world)) as browser:
        browser.http_client.cookies.set("session_token", world.token)
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        browser.find(kind=ui.input).type(world.tag)
        await _rows_once(browser, [world.oldest])

        browser.find(marker="export-csv").click()
        everything = await browser.download.next(timeout=5)
        assert _exported_emails(everything.content) == [
            emails["oldest"],
            emails["middle"],
            emails["newest"],
        ]

        _tick(browser, [world.oldest])
        browser.find(marker="export-csv").click()
        ticked = await browser.download.next(timeout=5)
        assert _exported_emails(ticked.content) == [emails["oldest"]]
