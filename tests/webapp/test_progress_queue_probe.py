"""Progress and the queue card follow the same standing for the signed-in viewer."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from uuid import UUID

import pytest
from nicegui.client import Client
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, Session
from openscientist.job.queue import read_queue
from openscientist.job.repository import set_queue_reason
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.queue import queue_hold
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.admin_row import set_admin_settings_row
from tests.db_outage import Forwarder
from tests.webapp import test_queue_card
from tests.webapp.conftest import ServedPage, tick_timers

queue_pair = test_queue_card.line


def _doing_now(client: Client) -> str:
    labels = test_queue_card._labels(client)
    return labels[labels.index("Doing now") + 1]


@pytest.mark.parametrize("show_costs", [True, False])
async def test_progress_explains_a_hold_on_the_job_ahead(
    database: Forwarder,
    test_engine: AsyncEngine,
    queue_pair: test_queue_card._Line,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    show_costs: bool,
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(web_app._state, "job_manager", manager)
    await set_admin_settings_row(test_engine, max_concurrent_jobs=1, show_job_costs=show_costs)
    await test_queue_card._set_reason(test_engine, queue_pair.ahead)
    queue = await read_queue(manager.busy_job_ids())
    standing = queue.standing(queue_pair.owned)
    assert standing is not None and standing.position == 2
    assert (standing.busy, standing.slots, standing.held_by) == (0, 1, test_queue_card._REASON)
    assert queue.entries[1].queue_reason is None

    client, _ = await served_page(
        queue_pair.owner_token, lambda: job_detail_page(queue_pair.owned), lambda c: None
    )
    expected = queue_hold(standing, show_costs)
    assert expected in test_queue_card._card_lines(client)
    assert _doing_now(client) == expected
    if not show_costs:
        assert "$" not in expected
    labels = test_queue_card._labels(client)
    assert "Ahead in line" not in labels
    assert all("other-" not in label for label in labels)


async def test_progress_refreshes_queue_holds_without_a_change_to_its_job(
    database: Forwarder,
    test_engine: AsyncEngine,
    queue_pair: test_queue_card._Line,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(web_app._state, "job_manager", manager)
    await test_queue_card._set_reason(test_engine, queue_pair.ahead)
    client, _ = await served_page(
        queue_pair.owner_token, lambda: job_detail_page(queue_pair.owned), lambda c: None
    )
    initial = _doing_now(client)
    assert "budget limit" in initial
    assert "$100.00" in initial

    await set_admin_settings_row(test_engine, show_job_costs=False)
    await tick_timers(client, 5.0)
    hidden = "The queue waits on a budget limit. The project reached its monthly cost limit."
    assert _doing_now(client) == test_queue_card._card_lines(client)[1] == hidden
    assert initial not in test_queue_card._labels(client)

    # A legacy message about the first job must not be sent to the next owner.
    await set_queue_reason(queue_pair.ahead, "Job cost limit of $13.00 reached.")
    await tick_timers(client, 5.0)
    assert (
        _doing_now(client)
        == test_queue_card._card_lines(client)[1]
        == ("The queue waits on a budget limit.")
    )
    assert all("reached its cost limit" not in label for label in test_queue_card._labels(client))

    await set_queue_reason(queue_pair.ahead, None)
    await tick_timers(client, 5.0)
    ahead = "Other jobs are ahead in the queue."
    assert _doing_now(client) == test_queue_card._card_lines(client)[1] == ahead

    await set_admin_settings_row(test_engine, max_concurrent_jobs=2, show_job_costs=False)
    await tick_timers(client, 5.0)
    assert _doing_now(client) == test_queue_card._card_lines(client)[1] == "Starting shortly."

    # A tracked worker holds a slot. Its thread need not execute a job.
    manager._running_jobs["active-worker"] = Thread()
    await tick_timers(client, 5.0)
    assert _doing_now(client) == test_queue_card._card_lines(client)[1] == ahead

    await set_admin_settings_row(test_engine, max_concurrent_jobs=1, show_job_costs=False)
    await tick_timers(client, 5.0)
    assert (
        _doing_now(client) == test_queue_card._card_lines(client)[1] == "Waiting for a free slot."
    )

    manager._running_jobs.clear()
    await set_admin_settings_row(test_engine, max_concurrent_jobs=0, show_job_costs=False)
    await tick_timers(client, 5.0)
    assert (
        _doing_now(client)
        == test_queue_card._card_lines(client)[1]
        == ("No job slots are configured.")
    )

    await test_queue_card._set_status(test_engine, queue_pair.owned, "running")
    await tick_timers(client, 5.0)
    assert _doing_now(client) == "Research is running."
    assert test_queue_card._card_lines(client) == []
    await tick_timers(client, 2.0)
    assert _doing_now(client) == "Research is running."
    assert test_queue_card._card_lines(client) == []


@pytest.mark.parametrize("view_head", [True, False], ids=["own-hold", "inherited-hold"])
async def test_public_queue_view_hides_costs_and_stops_after_access_is_revoked(
    database: Forwarder,
    test_engine: AsyncEngine,
    queue_pair: test_queue_card._Line,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    view_head: bool,
) -> None:
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    await test_queue_card._set_reason(test_engine, queue_pair.ahead)
    job_id = queue_pair.ahead if view_head else queue_pair.owned
    async with AsyncSession(test_engine) as db:
        ahead = await db.get_one(Job, UUID(queue_pair.ahead))
        job = await db.get_one(Job, UUID(job_id))
        job.is_public = True
        viewer_id = queue_pair.owner_id if view_head else ahead.owner_id
        assert viewer_id is not None
        login, token = Session.issue(
            user_id=viewer_id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    client, _ = await served_page(token, lambda: job_detail_page(job_id), lambda c: None)
    hidden = "The queue waits on a budget limit. The project reached its monthly cost limit."
    assert _doing_now(client) == test_queue_card._card_lines(client)[1] == hidden
    labels = test_queue_card._labels(client)
    assert [label for label in labels if "$" in label] == []
    if view_head:
        assert "Waiting on: The project reached its monthly cost limit." in labels

    await set_queue_reason(queue_pair.ahead, "Project 24-hour spend limit of $50.00 reached.")
    await tick_timers(client, 5.0)
    hidden = "The queue waits on a budget limit. The project reached its 24-hour cost limit."
    assert _doing_now(client) == test_queue_card._card_lines(client)[1] == hidden
    labels = test_queue_card._labels(client)
    assert [label for label in labels if "$" in label] == []
    if view_head:
        assert "Waiting on: The project reached its 24-hour cost limit." in labels
    timer = test_queue_card._queue_timer(client)

    async with AsyncSession(test_engine) as db:
        job = await db.get_one(Job, UUID(job_id))
        job.is_public = False
        await db.commit()
    await tick_timers(client, 5.0)
    assert timer.active is False
    assert test_queue_card._card_lines(client) == []
    assert "Access to this job has been revoked." in test_queue_card._labels(client)
