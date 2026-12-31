"""The Chat tab opens on the newest messages and loads older ones a page at
a time, until nothing older remains.

The page is built in a real signed-in NiceGUI client and read at the moment
NiceGUI sends it (see ``served_page``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import storage, ui
from nicegui.client import Client
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, JobChatMessage, Session, User
from openscientist.exceptions import BudgetExceededError, ChatStoppedError
from openscientist.job.types import JobStatus
from openscientist.job_chat import ChatAdmissionError, ChatResponseTooLargeError
from openscientist.job_chat import get_chat_history as real_get_chat_history
from openscientist.webapp_components.pages.job_detail import chat as chat_tab
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage, fire_click_twice

PAGE_SIZE = 50
TOTAL = 300


@pytest_asyncio.fixture
async def chat_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """A completed job with 300 committed chat messages and a live owner
    session."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"owner-{uuid4().hex}@chat-paging.test", name="Owner", is_approved=True)
        db.add(owner)
        await db.flush()
        job = Job(owner_id=owner.id, research_question="Chat question", status="completed")
        db.add(job)
        await db.flush()
        base = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(TOTAL):
            db.add(
                JobChatMessage(
                    job_id=job.id,
                    role="user" if i % 2 == 0 else "assistant",
                    content=f"Message {i}",
                    created_at=base + timedelta(seconds=i),
                )
            )
        owner_login, owner_login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(owner_login)
        await db.commit()
    yield {
        "job_id": str(job.id),
        "owner_token": owner_login_token,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(JobChatMessage).where(JobChatMessage.job_id == job.id))
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


@pytest_asyncio.fixture
async def empty_chat_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """A completed job with no committed chat messages and a live owner
    session."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"owner-{uuid4().hex}@chat-empty.test", name="Owner", is_approved=True)
        db.add(owner)
        await db.flush()
        job = Job(owner_id=owner.id, research_question="Chat question", status="completed")
        db.add(job)
        await db.flush()
        owner_login, owner_login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(owner_login)
        await db.commit()
    yield {
        "job_id": str(job.id),
        "owner_token": owner_login_token,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(JobChatMessage).where(JobChatMessage.job_id == job.id))
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The page reads the job directory and the latest job from the job manager."""

    async def get_job(job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=JobStatus.COMPLETED)

    monkeypatch.setattr(
        web_app._state, "job_manager", SimpleNamespace(jobs_dir=tmp_path, get_job=get_job)
    )


def _bubble_texts(client: Client) -> list[str]:
    """The texts of the message bubbles in the message list, top to bottom."""
    with client:
        scroll = next(
            element
            for element in client.elements.values()
            if isinstance(element, ui.scroll_area) and "chat-messages-scroll" in element.classes
        )
        texts: list[str] = []
        for descendant in scroll.descendants():
            if isinstance(descendant, ui.label):
                texts.append(descendant.text)
            elif isinstance(descendant, ui.markdown):
                texts.append(descendant.content)
    return texts


def _load_button(client: Client) -> ui.button:
    for element in client.elements.values():
        if isinstance(element, ui.button) and element.text == "Load earlier messages":
            return element
    raise AssertionError("the Load earlier messages button is missing")


def _load_button_visible(client: Client, button: ui.button) -> bool:
    return not button.is_deleted and "hidden" not in button.classes


def _empty_state_visible(client: Client) -> bool:
    """Whether the message list still shows the placeholder of an empty chat."""
    with client:
        scroll = next(
            element
            for element in client.elements.values()
            if isinstance(element, ui.scroll_area) and "chat-messages-scroll" in element.classes
        )
        for descendant in scroll.descendants():
            if isinstance(descendant, ui.label) and descendant.text == "Start a conversation":
                return True
    return False


async def _until(condition, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + 10
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"{what} within 10 s"
        await asyncio.sleep(0.02)


def _click(client: Client, button: ui.button) -> None:
    """Fire the button's click the way NiceGUI's socket handler does."""
    listener = next(iter(button._event_listeners.values()))
    assert listener.handler is not None
    storage.request_contextvar.set(listener.request)
    with client, button.parent_slot or nullcontext():
        listener.handler(None)


async def _served(
    database: Forwarder, chat_job: dict[str, str], served_page: ServedPage
) -> tuple[Client, list[str]]:
    client, sent = await served_page(
        chat_job["owner_token"],
        lambda: job_detail_page(chat_job["job_id"]),
        _bubble_texts,
    )
    return client, sent


@pytest.mark.asyncio
async def test_the_first_html_holds_the_newest_messages(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
) -> None:
    """With 300 committed messages the first HTML holds messages 251 to 300
    in order, and offers the load-earlier control."""
    client, sent = await _served(database, chat_job, served_page)

    assert sent == [f"Message {i}" for i in range(TOTAL - PAGE_SIZE, TOTAL)]
    assert _load_button_visible(client, _load_button(client))


@pytest.mark.asyncio
async def test_one_press_loads_the_previous_page(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
) -> None:
    """One press of the control shows messages 201 to 300 in order, and the
    control stays offered."""
    client, _ = await _served(database, chat_job, served_page)
    button = _load_button(client)
    _click(client, button)
    await _until(lambda: len(_bubble_texts(client)) >= 2 * PAGE_SIZE, "page loaded")

    assert _bubble_texts(client) == [f"Message {i}" for i in range(TOTAL - 2 * PAGE_SIZE, TOTAL)]
    assert _load_button_visible(client, button)


@pytest.mark.asyncio
async def test_the_control_is_gone_when_everything_is_shown(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
) -> None:
    """Pressing the control until nothing older remains shows all 300
    messages in order and hides the control."""
    client, _ = await _served(database, chat_job, served_page)
    button = _load_button(client)
    shown = PAGE_SIZE
    for _ in range(TOTAL // PAGE_SIZE):
        if not _load_button_visible(client, button):
            break
        _click(client, button)
        shown = min(shown + PAGE_SIZE, TOTAL)
        await _until(lambda s=shown: len(_bubble_texts(client)) >= s, "page loaded")

    assert _bubble_texts(client) == [f"Message {i}" for i in range(TOTAL)]
    assert not _load_button_visible(client, button)


@pytest.mark.asyncio
async def test_two_simultaneous_presses_load_one_page(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two presses dispatched together prepend one page, not two."""
    client, _ = await _served(database, chat_job, served_page)
    button = _load_button(client)
    await fire_click_twice(button, client, monkeypatch)

    assert _bubble_texts(client) == [f"Message {i}" for i in range(TOTAL - 2 * PAGE_SIZE, TOTAL)]
    assert _load_button_visible(client, button)


async def _send_and_commit_turn(
    session: AsyncSession, job_id: UUID, message: str, job_dir: Path, sender_id: UUID
) -> str:
    """Commit the turn's user and assistant rows the way the container path does."""
    now = datetime.now(UTC)
    session.add_all(
        [
            JobChatMessage(job_id=job_id, role="user", content=message, created_at=now),
            JobChatMessage(
                job_id=job_id,
                role="assistant",
                content=f"Reply to {message}",
                created_at=now + timedelta(microseconds=1),
            ),
        ]
    )
    await session.commit()
    return f"Reply to {message}"


@pytest.mark.asyncio
async def test_a_send_keeps_the_shown_window_and_appends_the_new_messages(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a send the newest two messages appear and every message already
    shown stays shown."""
    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    client, _ = await _served(database, chat_job, served_page)

    textarea = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
    send_btn = next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.button) and e.props.get("icon") == "send"
    )
    textarea.value = "What next?"
    _click(client, send_btn)
    await _until(lambda: len(_bubble_texts(client)) >= PAGE_SIZE + 2, "turn committed")

    assert _bubble_texts(client) == [f"Message {i}" for i in range(TOTAL - PAGE_SIZE, TOTAL)] + [
        "What next?",
        "Reply to What next?",
    ]
    assert _load_button_visible(client, _load_button(client))


@pytest.mark.asyncio
async def test_a_load_earlier_click_during_a_send_reload_keeps_the_loaded_page(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Load earlier press whose page query overlaps the send's reload keeps
    the loaded page and appends the new turn once, in order."""
    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    load_earlier_reached = asyncio.Event()
    send_reached = asyncio.Event()
    release_earlier = asyncio.Event()
    release_send = asyncio.Event()

    async def gated_history(
        session: AsyncSession,
        job_id: UUID,
        *,
        limit: int | None = 50,
        before: JobChatMessage | None = None,
        since: JobChatMessage | None = None,
        after: JobChatMessage | None = None,
    ) -> list[JobChatMessage]:
        """The real query behind one gate per handler, so the two handlers'
        writes run in the order the test releases them."""
        real = cast(Callable[..., Awaitable[list[JobChatMessage]]], real_get_chat_history)
        if before is not None:
            load_earlier_reached.set()
            await release_earlier.wait()
        elif since is not None or after is not None:
            send_reached.set()
            await release_send.wait()
        if since is not None:
            return await real(session, job_id, limit=limit, before=before, since=since)
        if after is not None:
            return await real(session, job_id, limit=limit, before=before, after=after)
        return await real(session, job_id, limit=limit, before=before)

    monkeypatch.setattr(chat_tab, "get_chat_history", gated_history)
    client, _ = await _served(database, chat_job, served_page)

    load_btn = _load_button(client)
    textarea = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
    send_btn = next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.button) and e.props.get("icon") == "send"
    )

    _click(client, load_btn)
    textarea.value = "What next?"
    _click(client, send_btn)
    await _until(lambda: "What next?" in _bubble_texts(client), "the user bubble to appear")
    await _until(send_reached.is_set, "the send's reload to reach its query")

    release_earlier.set()
    await _until(lambda: len(_bubble_texts(client)) >= 2 * PAGE_SIZE, "the earlier page to appear")
    release_send.set()
    await _until(lambda: "Reply to What next?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == [
        f"Message {i}" for i in range(TOTAL - 2 * PAGE_SIZE, TOTAL)
    ] + ["What next?", "Reply to What next?"]
    assert _load_button_visible(client, load_btn)


@pytest.mark.asyncio
async def test_a_send_from_an_empty_chat_replaces_the_placeholder(
    database: Forwarder,
    empty_chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first committed turn replaces the empty state with the user and
    assistant messages."""
    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    client, _ = await _served(database, empty_chat_job, served_page)

    assert _empty_state_visible(client)

    textarea = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
    send_btn = next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.button) and e.props.get("icon") == "send"
    )
    textarea.value = "Hello?"
    _click(client, send_btn)
    await _until(lambda: "Reply to Hello?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == ["Hello?", "Reply to Hello?"]
    assert not _empty_state_visible(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ChatResponseTooLargeError("The chat response is too large to show."),
        ChatAdmissionError("A reply is already running for this job."),
        ChatAdmissionError("All chat slots are busy. Please try again later."),
    ],
)
async def test_a_chat_refusal_is_reported_to_the_user(
    database: Forwarder,
    empty_chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    error: RuntimeError,
) -> None:
    """The user sees why the reply is missing, and the chat stays usable."""

    async def refused(*_args: object, **_kwargs: object) -> str:
        raise error

    notified: list[str] = []
    monkeypatch.setattr(chat_tab, "send_chat_message", refused)
    monkeypatch.setattr(chat_tab.ui, "notify", lambda message, **_kw: notified.append(message))
    client, _ = await _served(database, empty_chat_job, served_page)

    textarea = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
    send_btn = next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.button) and e.props.get("icon") == "send"
    )
    textarea.value = "Hello?"
    _click(client, send_btn)
    await _until(lambda: bool(notified), "the refusal to be shown")

    assert notified == [str(error)]
    await _until(lambda: textarea.enabled, "the input to be usable again")


def _chat_controls(client: Client) -> tuple[ui.textarea, ui.button]:
    textarea = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
    send_btn = next(
        e
        for e in client.elements.values()
        if isinstance(e, ui.button) and e.props.get("icon") == "send"
    )
    return textarea, send_btn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        BudgetExceededError("The job limit is reached."),
        ChatStoppedError("The chat was stopped."),
        ChatAdmissionError("A reply is already running for this job."),
        RuntimeError("Chat container produced no response"),
    ],
)
async def test_a_message_that_was_not_stored_returns_to_the_input(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    async def failed(*_args: object, **_kwargs: object) -> str:
        raise error

    notified: list[str] = []
    monkeypatch.setattr(chat_tab, "send_chat_message", failed)
    monkeypatch.setattr(chat_tab.ui, "notify", lambda message, **_kw: notified.append(message))
    client, shown = await _served(database, chat_job, served_page)
    textarea, send_btn = _chat_controls(client)

    textarea.value = "What next?"
    _click(client, send_btn)
    await _until(lambda: notified and send_btn.enabled, "the send to end")

    assert textarea.value == "What next?"
    assert _bubble_texts(client) == shown


@pytest.mark.asyncio
async def test_a_failed_message_never_overwrites_newer_text(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failed text stays readable in the chat, marked as not sent, also
    after a later message is answered."""
    release = asyncio.Event()

    async def failed(*_args: object, **_kwargs: object) -> str:
        await release.wait()
        raise RuntimeError("Chat container produced no response")

    monkeypatch.setattr(chat_tab, "send_chat_message", failed)
    client, shown = await _served(database, chat_job, served_page)
    textarea, send_btn = _chat_controls(client)

    textarea.value = "What next?"
    _click(client, send_btn)
    await _until(lambda: "What next?" in _bubble_texts(client), "the bubble to appear")
    textarea.value = "And then?"
    release.set()
    await _until(lambda: send_btn.enabled, "the send to end")

    assert textarea.value == "And then?"
    assert _bubble_texts(client) == [*shown, "What next?", "Not sent"]

    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    _click(client, send_btn)
    await _until(lambda: "Reply to And then?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == [
        *shown,
        "What next?",
        "Not sent",
        "And then?",
        "Reply to And then?",
    ]


async def _fail_a_send_while_typing(
    client: Client, monkeypatch: pytest.MonkeyPatch, message: str, newer: str
) -> None:
    release = asyncio.Event()

    async def failed(*_args: object, **_kwargs: object) -> str:
        await release.wait()
        raise RuntimeError("Chat container produced no response")

    monkeypatch.setattr(chat_tab, "send_chat_message", failed)
    textarea, send_btn = _chat_controls(client)
    textarea.value = message
    _click(client, send_btn)
    await _until(lambda: message in _bubble_texts(client), "the bubble to appear")
    textarea.value = newer
    release.set()
    await _until(lambda: "Not sent" in _bubble_texts(client), "the message to be marked")
    await _until(lambda: send_btn.enabled, "the send to end")


@pytest.mark.asyncio
async def test_the_first_reply_keeps_a_message_marked_not_sent(
    database: Forwarder,
    empty_chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = await _served(database, empty_chat_job, served_page)
    await _fail_a_send_while_typing(client, monkeypatch, "What next?", "And then?")

    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    _click(client, _chat_controls(client)[1])
    await _until(lambda: "Reply to And then?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == ["And then?", "Reply to And then?", "What next?", "Not sent"]


@pytest.mark.asyncio
async def test_a_retried_load_keeps_a_message_marked_not_sent(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two presses of the retry show the messages once."""

    async def unreadable(*_args: object, **_kwargs: object) -> list[JobChatMessage]:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(chat_tab, "get_chat_history", unreadable)
    client, _ = await _served(database, chat_job, served_page)
    await _fail_a_send_while_typing(client, monkeypatch, "What next?", "And then?")

    monkeypatch.setattr(chat_tab, "get_chat_history", real_get_chat_history)
    retry = next(
        e for e in client.elements.values() if isinstance(e, ui.button) and e.text == "Try again"
    )
    await fire_click_twice(retry, client, monkeypatch)

    assert _bubble_texts(client) == [
        *(f"Message {i}" for i in range(TOTAL - PAGE_SIZE, TOTAL)),
        "What next?",
        "Not sent",
    ]


@pytest.mark.asyncio
async def test_a_stored_message_does_not_return_to_the_input(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection lost while the commit is acknowledged fails the send of a
    turn the database holds."""

    async def stored_then_failed(
        session: AsyncSession, job_id: UUID, message: str, job_dir: Path, sender_id: UUID
    ) -> str:
        await _send_and_commit_turn(session, job_id, message, job_dir, sender_id)
        raise ConnectionError("connection lost")

    notified: list[str] = []
    monkeypatch.setattr(chat_tab, "send_chat_message", stored_then_failed)
    monkeypatch.setattr(chat_tab.ui, "notify", lambda message, **_kw: notified.append(message))
    client, shown = await _served(database, chat_job, served_page)
    textarea, send_btn = _chat_controls(client)

    textarea.value = "What next?"
    _click(client, send_btn)
    await _until(lambda: "Reply to What next?" in _bubble_texts(client), "the reply to appear")
    await _until(lambda: send_btn.enabled, "the send to end")

    assert textarea.value == ""
    assert _bubble_texts(client) == [*shown, "What next?", "Reply to What next?"]
    assert notified == []


@pytest.mark.asyncio
async def test_a_chat_that_cannot_be_loaded_says_so_and_can_be_retried(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unreadable(*_args: object, **_kwargs: object) -> list[JobChatMessage]:
        raise ConnectionError("connection lost")

    def retry_button() -> ui.button:
        return next(
            e
            for e in client.elements.values()
            if isinstance(e, ui.button) and e.text == "Try again"
        )

    monkeypatch.setattr(chat_tab, "get_chat_history", unreadable)
    client, sent = await _served(database, chat_job, served_page)
    banner = [
        "The chat messages could not be loaded",
        "They are not lost. Try again in a moment.",
    ]
    assert sent == banner

    first_retry = retry_button()
    _click(client, first_retry)
    await _until(lambda: first_retry.is_deleted, "the second attempt to fail")
    assert _bubble_texts(client) == banner

    monkeypatch.setattr(chat_tab, "get_chat_history", real_get_chat_history)
    _click(client, retry_button())
    await _until(lambda: len(_bubble_texts(client)) >= PAGE_SIZE, "the messages to appear")

    assert _bubble_texts(client) == [f"Message {i}" for i in range(TOTAL - PAGE_SIZE, TOTAL)]
    assert _load_button_visible(client, _load_button(client))


@pytest.mark.asyncio
async def test_a_send_after_a_failed_load_shows_the_conversation(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unreadable(*_args: object, **_kwargs: object) -> list[JobChatMessage]:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(chat_tab, "get_chat_history", unreadable)
    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    client, _ = await _served(database, chat_job, served_page)
    monkeypatch.setattr(chat_tab, "get_chat_history", real_get_chat_history)
    textarea, send_btn = _chat_controls(client)

    textarea.value = "What next?"
    _click(client, send_btn)
    await _until(lambda: "Reply to What next?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == [
        f"Message {i}" for i in range(TOTAL - PAGE_SIZE + 2, TOTAL)
    ] + ["What next?", "Reply to What next?"]
    assert _load_button_visible(client, _load_button(client))


UNREAD_ANSWER = ["The answer could not be loaded", "It is not lost. Try again in a moment."]


async def _send_with_unread_answer(
    client: Client, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    """Send ``message``, whose turn is stored and then cannot be read back."""

    async def unreadable(*_args: object, **_kwargs: object) -> list[JobChatMessage]:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(chat_tab, "send_chat_message", _send_and_commit_turn)
    monkeypatch.setattr(chat_tab, "get_chat_history", unreadable)
    textarea, send_btn = _chat_controls(client)
    textarea.value = message
    _click(client, send_btn)
    await _until(lambda: message in _bubble_texts(client), "the bubble to appear")
    await _until(lambda: send_btn.enabled, "the send to end")


def _retry_buttons(client: Client) -> list[ui.button]:
    return [
        e for e in client.elements.values() if isinstance(e, ui.button) and e.text == "Try again"
    ]


@pytest.mark.asyncio
async def test_an_answer_that_cannot_be_read_back_says_so_and_can_be_retried(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, shown = await _served(database, chat_job, served_page)
    await _send_with_unread_answer(client, monkeypatch, "What next?")

    assert _bubble_texts(client) == [*shown, "What next?", *UNREAD_ANSWER]
    assert _chat_controls(client)[0].value == ""

    [first_retry] = _retry_buttons(client)
    _click(client, first_retry)
    await _until(lambda: first_retry.is_deleted, "the second attempt to fail")
    assert _bubble_texts(client) == [*shown, "What next?", *UNREAD_ANSWER]

    monkeypatch.setattr(chat_tab, "get_chat_history", real_get_chat_history)
    [retry] = _retry_buttons(client)
    await fire_click_twice(retry, client, monkeypatch)

    assert _bubble_texts(client) == [*shown, "What next?", "Reply to What next?"]


@pytest.mark.asyncio
async def test_the_next_answer_brings_the_unread_one(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, shown = await _served(database, chat_job, served_page)
    await _send_with_unread_answer(client, monkeypatch, "What next?")

    monkeypatch.setattr(chat_tab, "get_chat_history", real_get_chat_history)
    textarea, send_btn = _chat_controls(client)
    textarea.value = "And then?"
    _click(client, send_btn)
    await _until(lambda: "Reply to And then?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == [
        *shown,
        "What next?",
        "Reply to What next?",
        "And then?",
        "Reply to And then?",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("pressed", [0, 1])
async def test_either_retry_shows_an_unloaded_chat_with_its_unread_answer_once(
    database: Forwarder,
    chat_job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    pressed: int,
) -> None:
    """Neither the messages of the page nor the answer to a send could be read."""

    async def unreadable(*_args: object, **_kwargs: object) -> list[JobChatMessage]:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(chat_tab, "get_chat_history", unreadable)
    client, _ = await _served(database, chat_job, served_page)
    await _send_with_unread_answer(client, monkeypatch, "What next?")

    retries = _retry_buttons(client)
    assert len(retries) == 2
    monkeypatch.setattr(chat_tab, "get_chat_history", real_get_chat_history)
    _click(client, retries[pressed])
    await _until(lambda: "Reply to What next?" in _bubble_texts(client), "the reply to appear")

    assert _bubble_texts(client) == [
        *(f"Message {i}" for i in range(TOTAL - PAGE_SIZE + 2, TOTAL)),
        "What next?",
        "Reply to What next?",
    ]
