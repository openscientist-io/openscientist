"""The owner's bin popup on a job page, which stops, cancels or deletes the
job, in a signed-in NiceGUI client, against real job rows and the real job
manager."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ElementFilter, ui
from nicegui.client import Client
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, Session, User
from openscientist.job.types import STOPPED_BY_USER
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage, fire_clicks
from tests.webapp.test_dialogs_prerendered import _fire_table_event, _owned_table

STOP = "Stop and write report"
CANCEL = "Cancel without report"
DELETE = "Delete"

MakeJob = Callable[..., Awaitable[dict[str, str]]]


@pytest_asyncio.fixture
async def make_job(test_engine: AsyncEngine) -> AsyncIterator[MakeJob]:
    """An owner with a live session and a job of theirs in ``status``."""
    created: list[tuple[UUID, UUID]] = []

    async def make(status: str, stop_request: str | None = None) -> dict[str, str]:
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            owner = User(email=f"owner-{uuid4().hex}@stop.test", name="Owner", is_approved=True)
            db.add(owner)
            await db.flush()
            job = Job(
                owner_id=owner.id,
                research_question="Stop question",
                status=status,
                current_iteration=2,
                max_iterations=5,
                stop_request=stop_request,
            )
            db.add(job)
            await db.flush()
            login, login_token = Session.issue(
                user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
            )
            db.add(login)
            await db.commit()
        created.append((job.id, owner.id))
        return {"job_id": str(job.id), "token": login_token}

    yield make
    async with AsyncSession(test_engine) as db:
        for job_id, owner_id in created:
            await db.execute(delete(Job).where(Job.id == job_id))
            await db.execute(delete(User).where(User.id == owner_id))
        await db.commit()


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """The page's job manager, its queue pick held so no other test's job launches."""
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(web_app._state, "job_manager", manager)
    with patch.object(manager, "_start_next_queued_job"):
        yield


async def _served(served_page: ServedPage, job: dict[str, str]) -> Client:
    client, _sent = await served_page(
        job["token"], lambda: job_detail_page(job["job_id"]), lambda _client: None
    )
    return client


def _bin(client: Client) -> ui.button:
    with client:
        [bin_button] = [
            e
            for e in client.elements.values()
            if isinstance(e, ui.button)
            and e.props.get("aria-label") in ("Delete job", "End or delete job")
        ]
    return bin_button


def _rows(client: Client) -> dict[str, ui.item]:
    """The popup's rows by title."""
    with client:
        return {
            next(
                label.text for label in item.descendants() if isinstance(label, ui.item_label)
            ): item
            for item in client.elements.values()
            if isinstance(item, ui.item)
        }


def _captions(client: Client) -> set[str]:
    with client:
        return {
            e.text
            for e in client.elements.values()
            if isinstance(e, ui.item_label) and "caption" in e.props
        }


def _open_dialogs(client: Client) -> list[ui.dialog]:
    with client:
        return [e for e in client.elements.values() if isinstance(e, ui.dialog) and e.value]


async def _open_popup(client: Client, monkeypatch: pytest.MonkeyPatch) -> dict[str, ui.item]:
    await fire_clicks(_bin(client), client, monkeypatch)
    assert len(_open_dialogs(client)) == 1
    return _rows(client)


def _dialog_button(client: Client, text: str) -> ui.button:
    """The button reading ``text`` in the one open dialog."""
    [dialog] = _open_dialogs(client)
    [button] = [e for e in dialog.descendants() if isinstance(e, ui.button) and e.text == text]
    return button


def _dialog_text(client: Client) -> str:
    [dialog] = _open_dialogs(client)
    return "\n".join(
        e.text for e in dialog.descendants() if isinstance(e, (ui.label, ui.item_label))
    )


async def _exists(test_engine: AsyncEngine, job: dict[str, str]) -> bool:
    async with AsyncSession(test_engine) as db:
        return await db.get(Job, UUID(job["job_id"])) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "running"])
async def test_a_job_is_deleted_from_its_page_only_once_the_question_is_confirmed(
    database: Forwarder,
    test_engine: AsyncEngine,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    job = await make_job(status)
    client = await _served(served_page, job)

    async def ask() -> None:
        await fire_clicks(_bin(client), client, monkeypatch)
        if status == "running":
            await fire_clicks(_rows(client)[DELETE], client, monkeypatch)

    await ask()
    assert (await _row(test_engine, job)).status == status
    text = _dialog_text(client)
    assert "Stop question" in text
    assert "deleted for everyone who can see the job. This cannot be undone." in text
    assert ("It has not ended and will be cancelled first." in text) is (status == "running")

    [cancel] = _dialog_button(client, "Cancel")._event_listeners.values()
    assert cancel.handler is not None
    with client:
        cancel.handler(None)
    assert _open_dialogs(client) == []
    assert (await _row(test_engine, job)).status == status

    await ask()
    await fire_clicks(_dialog_button(client, "Delete 1 job"), client, monkeypatch)
    assert not await _exists(test_engine, job)


async def _row(test_engine: AsyncEngine, job: dict[str, str]) -> Job:
    async with AsyncSession(test_engine) as db:
        return (await db.execute(select(Job).where(Job.id == UUID(job["job_id"])))).scalar_one()


@pytest.mark.asyncio
async def test_stop_in_the_bin_popup_asks_a_running_job_to_finish_early(
    database: Forwarder,
    test_engine: AsyncEngine,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await make_job("running")
    client = await _served(served_page, job)
    assert _rows(client) == {}

    rows = await _open_popup(client, monkeypatch)

    assert list(rows) == [STOP, CANCEL, DELETE]
    assert all(row.enabled for row in rows.values())
    assert (await _row(test_engine, job)).stop_request is None

    await fire_clicks(rows[STOP], client, monkeypatch)

    row = await _row(test_engine, job)
    assert row.stop_request == STOPPED_BY_USER
    assert row.status == "running"
    assert _open_dialogs(client) == []


@pytest.mark.asyncio
async def test_cancel_in_the_bin_popup_cancels_without_a_stop_request(
    database: Forwarder,
    test_engine: AsyncEngine,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await make_job("running")
    client = await _served(served_page, job)
    rows = await _open_popup(client, monkeypatch)

    await fire_clicks(rows[CANCEL], client, monkeypatch)

    row = await _row(test_engine, job)
    assert row.status == "cancelled"
    assert row.stop_request is None


@pytest.mark.asyncio
async def test_a_job_writing_its_report_offers_cancel_but_no_stop(
    database: Forwarder,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _served(served_page, await make_job("generating_report"))
    rows = await _open_popup(client, monkeypatch)

    assert not rows[STOP].enabled
    assert rows[CANCEL].enabled
    captions = _captions(client)
    assert "The report is already being written." in captions
    assert "End the job now and discard the report being written." in captions


@pytest.mark.asyncio
async def test_a_job_already_stopping_shows_it_and_offers_no_second_stop(
    database: Forwarder,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _served(served_page, await make_job("running", stop_request=STOPPED_BY_USER))
    rows = await _open_popup(client, monkeypatch)

    assert STOP not in rows
    assert not rows["Stopping..."].enabled
    assert rows[CANCEL].enabled


@pytest.mark.asyncio
async def test_a_queued_job_offers_cancel_and_delete_only(
    database: Forwarder,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _served(served_page, await make_job("queued"))
    rows = await _open_popup(client, monkeypatch)

    assert list(rows) == [CANCEL, DELETE]


@pytest.mark.asyncio
async def test_stop_while_awaiting_feedback_ends_the_wait_and_asks_for_the_report(
    database: Forwarder,
    test_engine: AsyncEngine,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await make_job("awaiting_feedback")
    client = await _served(served_page, job)
    rows = await _open_popup(client, monkeypatch)
    assert (
        "Skip the remaining iterations and write the report from the findings so far."
        in _captions(client)
    )

    await fire_clicks(rows[STOP], client, monkeypatch)

    row = await _row(test_engine, job)
    assert row.stop_request == STOPPED_BY_USER
    assert row.status == "running"


@pytest.mark.asyncio
async def test_an_ended_job_s_bin_asks_at_once(
    database: Forwarder,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _served(served_page, await make_job("completed"))
    rows = await _open_popup(client, monkeypatch)

    assert list(rows) == ["Stop question"]
    with client:
        titles = {e.text for e in client.elements.values() if isinstance(e, ui.label)}
    assert "Delete job" in titles


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The messages the page shows through ``ui.notify``."""
    shown: list[str] = []
    monkeypatch.setattr(ui, "notify", lambda message, **_kwargs: shown.append(str(message)))
    return shown


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [STOP, CANCEL])
async def test_a_job_that_ended_while_the_popup_was_open_is_left_as_it_ended(
    database: Forwarder,
    test_engine: AsyncEngine,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[str],
    choice: str,
) -> None:
    job = await make_job("running")
    client = await _served(served_page, job)
    rows = await _open_popup(client, monkeypatch)
    async with AsyncSession(test_engine) as db:
        await db.execute(
            update(Job).where(Job.id == UUID(job["job_id"])).values(status="completed")
        )
        await db.commit()

    await fire_clicks(rows[choice], client, monkeypatch)

    assert notices == ["This job has already ended."]
    row = await _row(test_engine, job)
    assert row.status == "completed"
    assert row.stop_request is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "method", "message"),
    [
        (STOP, "finish_early", "Failed to stop the job. Please try again."),
        (CANCEL, "cancel_job", "Failed to cancel the job. Please try again."),
    ],
)
async def test_a_stop_or_cancel_that_fails_tells_the_owner(
    database: Forwarder,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[str],
    choice: str,
    method: str,
    message: str,
) -> None:
    job = await make_job("running")
    client = await _served(served_page, job)
    rows = await _open_popup(client, monkeypatch)
    monkeypatch.setattr(
        web_app._state.job_manager, method, AsyncMock(side_effect=RuntimeError("database gone"))
    )

    await fire_clicks(rows[choice], client, monkeypatch)

    assert notices == [message]


@pytest.mark.asyncio
async def test_cancelling_from_the_jobs_list_refreshes_the_row(
    database: Forwarder,
    test_engine: AsyncEngine,
    make_job: MakeJob,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await make_job("running")
    client, _sent = await served_page(job["token"], jobs_page, lambda _client: None)
    table = _owned_table(client)

    ticked = {"added": True, "rows": [{"job_id": job["job_id"]}], "keys": []}
    await _fire_table_event(table, "selection", ticked, client)
    with client:
        [delete_button] = ElementFilter(kind=ui.button, marker="delete-jobs")
    await fire_clicks(delete_button, client, monkeypatch)
    await fire_clicks(_rows(client)[CANCEL], client, monkeypatch)

    assert (await _row(test_engine, job)).status == "cancelled"
    [listed] = [row for row in table.rows if row["job_id"] == job["job_id"]]
    assert listed["status"] == "cancelled"
