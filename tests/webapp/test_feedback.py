"""Sending feedback from the jobs page and reading it on the admin page."""

from __future__ import annotations

import asyncio
import csv
import io
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ElementFilter, ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Job, Session, User, UserFeedback
from openscientist.database.models.user_feedback import FEEDBACK_MAX_LENGTH, FEEDBACK_MIN_LENGTH
from openscientist.webapp_components.components import feedback as feedback_component
from openscientist.webapp_components.components.feedback import render_feedback_button
from openscientist.webapp_components.pages import feedback_panel
from openscientist.webapp_components.pages.feedback_panel import render_feedback_panel
from openscientist.webapp_components.utils.permissions import AdminAccess
from tests.db_outage import Forwarder
from tests.webapp.conftest import tick


@dataclass(frozen=True)
class _People:
    sender: UUID
    sender_token: str
    admin: UUID
    admin_token: str


@pytest_asyncio.fixture
async def people(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_People]:
    """A signed-in user and a signed-in admin, with no feedback stored yet."""
    expires_at = datetime.now(UTC) + timedelta(days=1)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await db.execute(delete(UserFeedback))
        sender = User(email=f"sender-{uuid4().hex}@feedback.test", name="Grace Sender")
        admin = User(email=f"admin-{uuid4().hex}@feedback.test", name="Admin", is_approved=True)
        db.add_all([sender, admin])
        await db.flush()
        sender_login, sender_token = Session.issue(user_id=sender.id, expires_at=expires_at)
        admin_login, admin_token = Session.issue(user_id=admin.id, expires_at=expires_at)
        db.add_all([Administrator(user_id=admin.id), sender_login, admin_login])
        await db.commit()
    yield _People(sender.id, sender_token, admin.id, admin_token)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(UserFeedback))
        await db.execute(delete(Job).where(Job.owner_id == sender.id))
        await db.execute(delete(User).where(User.id.in_([sender.id, admin.id])))
        await db.commit()


async def _stored(test_engine: AsyncEngine) -> list[UserFeedback]:
    async with AsyncSession(test_engine) as db:
        return list((await db.execute(select(UserFeedback))).scalars())


def _feedback_table(browser: SimulatedBrowser) -> ui.table:
    assert browser.client is not None
    with browser.client:
        [table] = ElementFilter(kind=ui.table, marker="feedback-list")
    return table


def _listed(browser: SimulatedBrowser) -> list[dict[str, Any]]:
    """The rows the feedback table shows, none while it is hidden."""
    table = _feedback_table(browser)
    return list(table.rows) if table.visible else []


def _row(browser: SimulatedBrowser, message: str) -> dict[str, Any]:
    [row] = [row for row in _listed(browser) if message in row["message"]]
    return row


async def _until(check: Callable[[], bool]) -> None:
    """Wait for a background handler to make ``check`` true, for at most 5 s."""
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, "the panel never got there"
        await asyncio.sleep(0.02)


async def _should_list(browser: SimulatedBrowser, message: str) -> None:
    await _until(lambda: any(message in row["message"] for row in _listed(browser)))


async def _should_not_list(browser: SimulatedBrowser, message: str) -> None:
    await _until(lambda: all(message not in row["message"] for row in _listed(browser)))


def _act(browser: SimulatedBrowser, marker: str, *messages: str) -> None:
    """Tick the messages holding ``messages`` and press the button ``marker``."""
    tick(browser, "feedback-list", *(_row(browser, message) for message in messages))
    browser.find(marker=marker).click()


def _enabled(browser: SimulatedBrowser, marker: str) -> bool:
    [button] = browser.find(kind=ui.button, marker=marker).elements
    return bool(button.enabled)


@pytest.mark.asyncio
async def test_a_user_sends_feedback_from_the_dialog(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        await browser.should_see("Send feedback")
        browser.find(kind=ui.textarea).type("  The plots are too small to read  ")
        browser.find(kind=ui.button, content="Send").click()
        await browser.should_see("Thank you", retries=50)

    [stored] = await _stored(test_engine)
    assert stored.user_id == people.sender
    assert stored.message == "The plots are too small to read"


@pytest.mark.asyncio
async def test_a_reopened_dialog_keeps_a_draft_but_not_a_sent_message(people: _People) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        opener = browser.find(kind=ui.button, content="Feedback")
        opener.click()
        [message] = browser.find(kind=ui.textarea).elements
        message.set_value("The plots are too small to read")
        browser.find(kind=ui.button, content="Cancel").click()
        opener.click()
        assert message.value == "The plots are too small to read"

        browser.find(kind=ui.button, content="Send").click()
        await browser.should_see("Thank you", retries=50)
        assert browser.client is not None
        # The browser keeps the sent text until an update after the closing replaces it.
        browser.client.outbox.updates.clear()
        opener.click()
        assert message.id in browser.client.outbox.updates
        assert message.value == ""

        message.set_value("Another draft about the plots")
        browser.find(kind=ui.button, content="Cancel").click()
        opener.click()
        assert message.value == "Another draft about the plots"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["   ", "  " + "x" * (FEEDBACK_MIN_LENGTH - 1) + "  "])
async def test_an_empty_or_short_message_is_not_sent(
    people: _People, test_engine: AsyncEngine, message: str
) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        [field] = browser.find(kind=ui.textarea).elements
        field.set_value(message)
        assert field.error is None
        browser.find(kind=ui.button, content="Send").click()
        await _until(
            lambda: field.error == f"Please write at least {FEEDBACK_MIN_LENGTH} characters"
        )
        assert browser.notify.messages == []

        field.set_value("still too short")
        assert field.error is not None
        field.set_value("x" * FEEDBACK_MIN_LENGTH)
        assert field.error is None

    assert await _stored(test_engine) == []


@pytest.mark.asyncio
async def test_a_refused_draft_reopens_without_its_warning(people: _People) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        opener = browser.find(kind=ui.button, content="Feedback")
        opener.click()
        [field] = browser.find(kind=ui.textarea).elements
        field.set_value("Too short")
        browser.find(kind=ui.button, content="Send").click()
        await _until(lambda: field.error is not None)
        browser.find(kind=ui.button, content="Cancel").click()
        opener.click()
        assert (field.value, field.error) == ("Too short", None)


@pytest.mark.asyncio
async def test_a_sender_at_the_daily_limit_is_told_to_come_back_tomorrow(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add_all(
            UserFeedback(user_id=people.sender, message=f"Earlier message number {n}")
            for n in range(10)
        )
        await db.commit()

    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        browser.find(kind=ui.textarea).type("One more thing about the plots")
        browser.find(kind=ui.button, content="Send").click()
        await browser.should_see("Please try again tomorrow", retries=50)

    assert len(await _stored(test_engine)) == 10


@pytest.mark.asyncio
async def test_an_admin_reads_feedback_and_marks_it_read(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=people.sender, message="Line one is here\nLine two is here"))
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Line one is here\nLine two is here")
        row = _row(browser, "Line one")
        assert "Grace Sender" in row["sender"]
        assert row["unread"] is True
        await browser.should_see(kind=ui.input)
        _act(browser, "mark-read", "Line one")
        await _until(lambda: _row(browser, "Line one")["unread"] is False)

    [stored] = await _stored(test_engine)
    assert stored.read_at is not None
    assert stored.read_by == people.admin


@pytest.mark.asyncio
async def test_the_panel_offers_no_search_box_without_feedback(people: _People) -> None:
    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await browser.should_see("No feedback yet.", retries=50)
        await browser.should_not_see(kind=ui.input)


@pytest.mark.asyncio
async def test_an_overlong_message_is_not_sent(people: _People, test_engine: AsyncEngine) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        [field] = browser.find(kind=ui.textarea).elements
        field.set_value("x" * (FEEDBACK_MAX_LENGTH + 1))
        browser.find(kind=ui.button, content="Send").click()
        await _until(
            lambda: field.error == f"Please keep the message under {FEEDBACK_MAX_LENGTH} characters"
        )

    assert await _stored(test_engine) == []


@pytest.mark.asyncio
async def test_a_sender_whose_session_ended_is_asked_to_sign_in_again(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        browser.find(kind=ui.textarea).type("Still there after a long pause?")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Session).where(Session.user_id == people.sender))
            await db.commit()
        browser.find(kind=ui.button, content="Send").click()
        await browser.should_see("Your session has ended", retries=50)

    assert await _stored(test_engine) == []


@pytest.mark.asyncio
async def test_a_double_click_on_send_stores_the_message_once(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        browser.find(kind=ui.textarea).type("Only once please, not twice")
        # Both clicks land before the first handler runs and disables the button.
        browser.find(kind=ui.button, content="Send").click()
        browser.find(kind=ui.button, content="Send").click()
        await browser.should_see("Thank you", retries=50)

    assert [stored.message for stored in await _stored(test_engine)] == [
        "Only once please, not twice"
    ]


@pytest.mark.asyncio
async def test_a_database_outage_while_sending_tells_the_sender_it_failed(
    people: _People,
    test_engine: AsyncEngine,
    database: Forwarder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revalidate = feedback_component.revalidate_session

    async def revalidate_then_outage() -> dict[str, object] | None:
        user_info = await revalidate()
        database.down()
        return user_info

    monkeypatch.setattr(feedback_component, "revalidate_session", revalidate_then_outage)
    async with user_simulation(root=render_feedback_button) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        browser.find(kind=ui.textarea).type("Lost in the database outage")
        browser.find(kind=ui.button, content="Send").click()
        await browser.should_see("Your message could not be sent", retries=50)

    assert await _stored(test_engine) == []


def _outage_after_admin_check(database: Forwarder, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Bring the database down right after each admin check while the returned switch holds True."""
    armed = [False]
    check = feedback_panel.admin_access

    async def check_then_outage() -> AdminAccess | None:
        access = await check()
        if armed[0]:
            database.down()
        return access

    monkeypatch.setattr(feedback_panel, "admin_access", check_then_outage)
    return armed


@pytest.mark.asyncio
async def test_the_panel_shows_an_error_when_feedback_cannot_be_loaded(
    people: _People, database: Forwarder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _outage_after_admin_check(database, monkeypatch)[0] = True
    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await browser.should_see("Failed to load feedback", retries=50)


@pytest.mark.asyncio
async def test_a_failed_mark_keeps_the_message_unread_and_says_so(
    people: _People,
    test_engine: AsyncEngine,
    database: Forwarder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=people.sender, message="Please fix the export"))
        await db.commit()
    armed = _outage_after_admin_check(database, monkeypatch)

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Please fix the export")
        armed[0] = True
        _act(browser, "mark-read", "Please fix the export")
        await browser.should_see("Failed to mark the messages", retries=50)

    [stored] = await _stored(test_engine)
    assert stored.read_at is None


@pytest.mark.asyncio
async def test_marking_a_message_deleted_meanwhile_says_none_is_left(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=people.sender, message="Soon gone from the table"))
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Soon gone from the table")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(UserFeedback))
            await db.commit()
        _act(browser, "mark-read", "Soon gone from the table")
        await browser.should_see("No message left to mark as read", retries=50)
        await browser.should_see("No feedback yet.")


@pytest.mark.asyncio
async def test_a_message_from_a_deleted_account_names_no_sender(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=None, message="Sent before leaving the service"))
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Sent before leaving the service")
        row = _row(browser, "Sent before leaving the service")
        assert row["sender"] == "Deleted user"
        assert row["joined"] is None


@pytest.mark.asyncio
async def test_the_unread_count_follows_marks(people: _People, test_engine: AsyncEngine) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=people.sender, message="Count me among the unread"))
        await db.commit()
    counts: list[int] = []

    panel = partial(render_feedback_panel, str(people.admin), counts.append)
    async with user_simulation(root=panel) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await browser.should_see("1 unread of 1", retries=50)
        _act(browser, "mark-read", "Count me among the unread")
        await browser.should_see("0 unread of 1", retries=50)

    assert counts == [1, 0]


@pytest.mark.asyncio
async def test_a_non_admin_sees_no_feedback(people: _People, test_engine: AsyncEngine) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=people.sender, message="For admins only to read"))
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.sender))) as browser:
        browser.http_client.cookies.set("session_token", people.sender_token)
        await browser.open("/")
        await browser.should_see("Your admin session is no longer valid", retries=50)
        assert _listed(browser) == []


@pytest.mark.asyncio
async def test_a_demoted_admin_cannot_mark_feedback_read(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(UserFeedback(user_id=people.sender, message="Read me later, after lunch"))
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Read me later, after lunch")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Administrator).where(Administrator.user_id == people.admin))
            await db.commit()
        _act(browser, "mark-read", "Read me later, after lunch")
        await browser.should_see("Your admin session is no longer valid", retries=50)

    [stored] = await _stored(test_engine)
    assert stored.read_at is None


async def _add_feedback(test_engine: AsyncEngine, sender: UUID, *messages: str) -> list[UUID]:
    rows = [UserFeedback(user_id=sender, message=message) for message in messages]
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add_all(rows)
        await db.commit()
    return [row.id for row in rows]


async def _open_delete_dialog(browser: SimulatedBrowser, feedback_id: UUID, message: str) -> None:
    await browser.open("/")
    await _should_list(browser, message)
    assert _row(browser, message)["id"] == str(feedback_id)
    _act(browser, "delete-feedback", message)
    await browser.should_see("Delete this message?")


@pytest.mark.asyncio
async def test_an_admin_deletes_a_message_after_confirming(
    people: _People, test_engine: AsyncEngine
) -> None:
    doomed, _kept = await _add_feedback(
        test_engine, people.sender, "Delete me, I was a mistake", "Keep me, I am still useful"
    )
    counts: list[int] = []

    panel = partial(render_feedback_panel, str(people.admin), counts.append)
    async with user_simulation(root=panel) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await _open_delete_dialog(browser, doomed, "Delete me, I was a mistake")
        assert len(await _stored(test_engine)) == 2
        browser.find(kind=ui.button, content="Delete 1 message").click()
        await browser.should_see("Deleted 1 message", retries=50)
        await browser.should_see("1 unread of 1", retries=50)
        await _should_not_list(browser, "Delete me, I was a mistake")

    assert [stored.message for stored in await _stored(test_engine)] == [
        "Keep me, I am still useful"
    ]
    assert counts == [2, 1]


@pytest.mark.asyncio
async def test_cancelling_the_delete_keeps_the_message(
    people: _People, test_engine: AsyncEngine
) -> None:
    [kept] = await _add_feedback(test_engine, people.sender, "Second thoughts about this one")

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await _open_delete_dialog(browser, kept, "Second thoughts about this one")
        browser.find(kind=ui.button, content="Cancel").click()
        [dialog] = browser.find(kind=ui.dialog).elements
        assert dialog.value is False

    assert [stored.message for stored in await _stored(test_engine)] == [
        "Second thoughts about this one"
    ]


@pytest.mark.asyncio
async def test_a_demoted_admin_cannot_delete_feedback(
    people: _People, test_engine: AsyncEngine
) -> None:
    [kept] = await _add_feedback(test_engine, people.sender, "Not yours to delete, admin")

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await _open_delete_dialog(browser, kept, "Not yours to delete, admin")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Administrator).where(Administrator.user_id == people.admin))
            await db.commit()
        browser.find(kind=ui.button, content="Delete 1 message").click()
        await browser.should_see("Your admin session is no longer valid", retries=50)

    assert [stored.message for stored in await _stored(test_engine)] == [
        "Not yours to delete, admin"
    ]


@pytest.mark.asyncio
async def test_a_failed_delete_keeps_the_message_and_says_so(
    people: _People,
    test_engine: AsyncEngine,
    database: Forwarder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [kept] = await _add_feedback(test_engine, people.sender, "Survives the database outage")
    armed = _outage_after_admin_check(database, monkeypatch)

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await _open_delete_dialog(browser, kept, "Survives the database outage")
        armed[0] = True
        browser.find(kind=ui.button, content="Delete 1 message").click()
        await browser.should_see("Failed to delete the messages", retries=50)

    assert [stored.message for stored in await _stored(test_engine)] == [
        "Survives the database outage"
    ]


@pytest.mark.asyncio
async def test_deleting_a_message_deleted_meanwhile_says_none_is_left(
    people: _People, test_engine: AsyncEngine
) -> None:
    [gone] = await _add_feedback(test_engine, people.sender, "Deleted twice by two admins")

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await _open_delete_dialog(browser, gone, "Deleted twice by two admins")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(UserFeedback))
            await db.commit()
        browser.find(kind=ui.button, content="Delete 1 message").click()
        await browser.should_see("No ticked message is left to delete", retries=50)
        await browser.should_see("No feedback yet.")


@pytest.mark.asyncio
async def test_the_panel_shows_one_page_of_messages_and_counts_them_all(
    people: _People, test_engine: AsyncEngine
) -> None:
    # A day apart, so the sender's daily limit counts none of them.
    sent = datetime.now(UTC) - timedelta(days=30)
    async with AsyncSession(test_engine) as db:
        db.add_all(
            UserFeedback(
                user_id=people.sender,
                message=f"Message {index:02d} about the results",
                created_at=sent + timedelta(days=index),
            )
            for index in range(25)
        )
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Message 24")
        assert [row["message"][:10] for row in _listed(browser)] == [
            f"Message {index:02d}" for index in range(24, 14, -1)
        ]
        await browser.should_see("25 unread of 25")
        browser.find(marker="feedback-list").trigger(
            "request", {"pagination": {"page": 3, "rowsPerPage": 10}}
        )
        await _should_list(browser, "Message 04")
        assert [row["message"][:10] for row in _listed(browser)] == [
            f"Message {index:02d}" for index in range(4, -1, -1)
        ]
        await browser.should_see("25 unread of 25")


@pytest.mark.asyncio
async def test_a_message_shows_how_long_its_sender_has_been_a_user_and_their_jobs(
    people: _People, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        sender = await db.get(User, people.sender)
        assert sender is not None
        sender.created_at = datetime.now(UTC) - timedelta(days=3, hours=1)
        sender.is_approved = True
        db.add_all(
            Job(owner_id=people.sender, research_question=f"Question {n}", status="completed")
            for n in range(2)
        )
        db.add(UserFeedback(user_id=people.sender, message="Two jobs in, all is well"))
        await db.commit()

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Two jobs in, all is well")
        row = _row(browser, "Two jobs in, all is well")
        assert (row["joined"], row["jobs"], row["status"]) == (
            "Joined 3 days ago",
            "2 jobs",
            "Approved",
        )


async def _search(browser: SimulatedBrowser, text: str, hidden: str) -> None:
    """Search the panel for ``text`` and wait until ``hidden`` leaves the list."""
    await browser.open("/")
    await _should_list(browser, hidden)
    browser.find(kind=ui.input).type(text)
    await _should_not_list(browser, hidden)


@pytest.mark.asyncio
async def test_deleting_ticked_messages_spares_the_rest_and_counts_the_ones_gone_meanwhile(
    people: _People, test_engine: AsyncEngine
) -> None:
    messages = ("Printer jams on page two", "Printer is out of toner", "Plots look great today")
    jams, *_ = await _add_feedback(test_engine, people.sender, *messages)

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Plots look great today")
        assert not _enabled(browser, "delete-feedback")
        tick(
            browser,
            "feedback-list",
            _row(browser, "Printer jams"),
            _row(browser, "Printer is out"),
            {"id": "no-id", "unread": True},
        )
        browser.find(marker="delete-feedback").click()
        await browser.should_see("Delete these 2 messages?", retries=50)
        await browser.should_see(kind=ui.item_label, content="Printer jams on page two")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(UserFeedback).where(UserFeedback.id == jams))
            await db.commit()
        browser.find(kind=ui.button, content="Delete 2 messages").click()
        await browser.should_see("Deleted 1 message", retries=50)
        await _should_not_list(browser, "Printer")
        await _until(lambda: not _feedback_table(browser).selected)

    assert [stored.message for stored in await _stored(test_engine)] == ["Plots look great today"]


@pytest.mark.asyncio
async def test_ticked_messages_are_marked_read_and_unread(
    people: _People, test_engine: AsyncEngine
) -> None:
    await _add_feedback(
        test_engine,
        people.sender,
        "First of the messages",
        "Second of the messages",
        "Third, left alone today",
    )
    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "First of the messages")
        assert not _enabled(browser, "mark-unread")
        _act(browser, "mark-read", "First of the messages", "Second of the messages")
        await browser.should_see("Marked 2 messages as read", retries=50)
        await browser.should_see("1 unread of 3", retries=50)
        await _until(lambda: not _row(browser, "First")["unread"])

        tick(browser, "feedback-list", _row(browser, "First"), _row(browser, "Second"))
        assert not _enabled(browser, "mark-read")
        _act(browser, "mark-unread", "First of the messages", "Third, left alone today")
        await browser.should_see("Marked 1 message as unread", retries=50)
        await browser.should_see("2 unread of 3", retries=50)

    read = {stored.message: stored.read_by for stored in await _stored(test_engine)}
    assert read == {
        "First of the messages": None,
        "Second of the messages": people.admin,
        "Third, left alone today": None,
    }


@pytest.mark.asyncio
async def test_the_download_holds_only_the_ticked_messages(
    people: _People, test_engine: AsyncEngine
) -> None:
    await _add_feedback(
        test_engine, people.sender, "Ticked for the download", "Left alone on the server"
    )
    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Ticked for the download")
        _act(browser, "export-feedback", "Ticked for the download")
        download = await browser.download.next(timeout=5)
    rows = list(csv.reader(io.StringIO(download.content.decode("utf-8-sig"))))
    assert [row[1] for row in rows[1:]] == ["Ticked for the download"]


@pytest.mark.asyncio
async def test_marking_with_nothing_ticked_marks_every_listed_message_and_leaves_the_rest_unread(
    people: _People, test_engine: AsyncEngine
) -> None:
    await _add_feedback(
        test_engine,
        people.sender,
        "Printer jams on page two",
        "Printer is out of toner",
        "Plots look great today",
    )

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await _search(browser, "printer", "Plots look great today")
        browser.find(marker="mark-read").click()
        await browser.should_see("Marked 2 messages as read", retries=50)
        await browser.should_see("1 unread of 3", retries=50)

    read = {stored.message: stored.read_by for stored in await _stored(test_engine)}
    assert read == {
        "Printer jams on page two": people.admin,
        "Printer is out of toner": people.admin,
        "Plots look great today": None,
    }


@pytest.mark.asyncio
async def test_the_download_holds_every_listed_message_with_its_sender(
    people: _People, test_engine: AsyncEngine
) -> None:
    sent = datetime.now(UTC) - timedelta(days=3)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        sender = await db.get(User, people.sender)
        admin = await db.get(User, people.admin)
        assert sender is not None
        assert admin is not None
        sender.is_approved = True
        db.add(Job(owner_id=people.sender, research_question="Question", status="completed"))
        db.add_all(
            [
                UserFeedback(
                    user_id=people.sender,
                    message='=HYPERLINK("https://evil.test") click',
                    created_at=sent,
                ),
                UserFeedback(
                    user_id=None,
                    message="Sent before leaving the service",
                    created_at=sent + timedelta(hours=1),
                ),
                UserFeedback(
                    user_id=people.sender,
                    message="Read already, thank you",
                    created_at=sent + timedelta(hours=2),
                    read_at=sent + timedelta(hours=3),
                    read_by=people.admin,
                ),
            ]
        )
        await db.commit()
        sender_email, sender_joined, admin_email = sender.email, sender.created_at, admin.email

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Read already, thank you")
        browser.find(marker="export-feedback").click()
        download = await browser.download.next(timeout=5)

    rows = list(csv.reader(io.StringIO(download.content.decode("utf-8-sig"))))
    assert rows[0] == list(feedback_panel.FEEDBACK_CSV_HEADER)
    sender_cells = [
        "Grace Sender",
        sender_email,
        "feedback.test",
        "",
        sender_joined.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        "Approved",
        "",
        "1",
    ]
    assert [row[1:4] for row in rows[1:]] == [
        ["Sent before leaving the service", "", ""],
        ['\'=HYPERLINK("https://evil.test") click', "", ""],
        [
            "Read already, thank you",
            (sent + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
            admin_email,
        ],
    ]
    assert [row[4:] for row in rows[1:]] == [[""] * 8, sender_cells, sender_cells]


_BULK_FAILURES = [
    ("delete-feedback", "Failed to load the messages"),
    ("mark-read", "Failed to mark the messages"),
    ("export-feedback", "Failed to export the messages"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("marker", "failure"), _BULK_FAILURES)
async def test_a_bulk_action_during_an_outage_changes_nothing_and_says_so(
    people: _People,
    test_engine: AsyncEngine,
    database: Forwarder,
    monkeypatch: pytest.MonkeyPatch,
    marker: str,
    failure: str,
) -> None:
    await _add_feedback(test_engine, people.sender, "Survives every bulk outage")
    armed = _outage_after_admin_check(database, monkeypatch)

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Survives every bulk outage")
        armed[0] = True
        _act(browser, marker, "Survives every bulk outage")
        await browser.should_see(failure, retries=50)
        await browser.should_not_see("Delete this message?")

    [stored] = await _stored(test_engine)
    assert stored.read_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [marker for marker, _ in _BULK_FAILURES])
async def test_a_demoted_admin_cannot_run_a_bulk_action(
    people: _People, test_engine: AsyncEngine, marker: str
) -> None:
    await _add_feedback(test_engine, people.sender, "Not yours to touch any more")

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Not yours to touch any more")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Administrator).where(Administrator.user_id == people.admin))
            await db.commit()
        _act(browser, marker, "Not yours to touch any more")
        await browser.should_see("Your admin session is no longer valid", retries=50)
        await browser.should_not_see("Delete this message?")

    [stored] = await _stored(test_engine)
    assert stored.read_at is None


@pytest.mark.asyncio
async def test_deleting_ticked_messages_after_they_are_gone_asks_nothing_and_shows_the_empty_list(
    people: _People, test_engine: AsyncEngine
) -> None:
    await _add_feedback(test_engine, people.sender, "Deleted meanwhile by another admin")

    async with user_simulation(root=partial(render_feedback_panel, str(people.admin))) as browser:
        browser.http_client.cookies.set("session_token", people.admin_token)
        await browser.open("/")
        await _should_list(browser, "Deleted meanwhile by another admin")
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(UserFeedback))
            await db.commit()
        _act(browser, "delete-feedback", "Deleted meanwhile by another admin")
        await browser.should_see("No feedback yet.", retries=50)
        await browser.should_not_see("Delete this message?")
