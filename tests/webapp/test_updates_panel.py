"""The admin Updates tab: what it offers, and the update requests it writes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from packaging.version import Version
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.admin_settings import current_admin_settings
from openscientist.auth import require_auth
from openscientist.database.models import Administrator, AdminSettings, Job, Session, User
from openscientist.releases import Release, ReleaseCheckError
from openscientist.update_gate import UpdateGate
from openscientist.update_handoff import Heartbeat, Phase, UpdateFolder, UpdateStatus
from openscientist.version import __version__
from openscientist.webapp_components.pages import updates_panel
from openscientist.webapp_components.pages.updates_panel import (
    UPDATER_INSTALL_COMMAND,
    render_updates_panel,
)
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder

_NEXT = Version(__version__).release[:2]
_STABLE = f"v{_NEXT[0]}.{_NEXT[1] + 1}.0"
_BETA = f"v{_NEXT[0]}.{_NEXT[1] + 2}.0b1"


def _release(tag: str, *, prerelease: bool = False) -> Release:
    return Release(
        tag=tag,
        version=Version(tag.removeprefix("v")),
        prerelease=prerelease,
        url=f"https://github.com/openscientist-io/openscientist/releases/tag/{tag}",
    )


@dataclass(frozen=True)
class _Admin:
    email: str
    token: str


@pytest_asyncio.fixture
async def admin(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Admin]:
    await set_admin_settings_row(test_engine)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"admin-{uuid4().hex}@updates.test", name="Admin", is_approved=True)
        db.add(user)
        await db.flush()
        login, token = Session.issue(user_id=user.id, expires_at=datetime.now(UTC) + timedelta(1))
        db.add_all([Administrator(user_id=user.id), login])
        await db.commit()
        user_id: UUID = user.id
    yield _Admin(user.email, token)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()
    await reset_admin_settings_row(test_engine)


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[UpdateGate]:
    folder = UpdateFolder(tmp_path)
    folder.request_dir.mkdir()
    folder.write_heartbeat(Heartbeat(version="0.2.0", beat_at=datetime.now(UTC)))
    update_gate = UpdateGate(folder)
    monkeypatch.setattr(
        web_app, "get_job_manager", Mock(return_value=Mock(update_gate=update_gate))
    )
    monkeypatch.setattr(updates_panel, "_checked", None)
    yield update_gate


def _releases(monkeypatch: pytest.MonkeyPatch, *releases: Release) -> None:
    async def fetch() -> list[Release]:
        return list(releases)

    monkeypatch.setattr(updates_panel, "fetch_releases", fetch)


@asynccontextmanager
async def _open(admin: _Admin) -> AsyncIterator[SimulatedBrowser]:
    async with user_simulation(root=require_auth(render_updates_panel)) as browser:
        browser.http_client.cookies.set("session_token", admin.token)
        await browser.open("/")
        yield browser


@pytest.mark.asyncio
async def test_the_newest_stable_release_is_offered(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    _releases(monkeypatch, _release(_BETA, prerelease=True), _release(_STABLE))
    async with _open(admin) as browser:
        await browser.should_see(f"Running OpenScientist {__version__}")
        await browser.should_see(f"OpenScientist {_STABLE} is available")
        await browser.should_not_see(_BETA)


@pytest.mark.asyncio
async def test_update_when_quiet_writes_a_wait_and_cancel_removes_it(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    _releases(monkeypatch, _release(_STABLE))
    resumed = Mock()
    monkeypatch.setattr(web_app.get_job_manager(), "start_queued_jobs", resumed)
    async with _open(admin) as browser:
        browser.find(kind=ui.button, content="Update when quiet").click()
        await browser.should_see(f"Waiting to update to {_STABLE}", retries=50)
        waiting = gate.folder.read_waiting()
        assert waiting is not None
        assert (waiting.tag, waiting.requested_by) == (_STABLE, admin.email)

        browser.find(kind=ui.button, content="Cancel").click()
        await browser.should_not_see(f"Waiting to update to {_STABLE}", retries=50)
    assert gate.folder.read_waiting() is None
    resumed.assert_called_once()


@pytest.mark.asyncio
async def test_update_now_asks_first_then_hands_the_request_over(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        browser.find(kind=ui.button, content="Update now").click()
        await browser.should_see(f"Update to {_STABLE} now?")
        assert gate.folder.read_request() is None

        browser.find(kind=ui.button, content="Update and restart").click()
        await browser.should_see(f"Updating to {_STABLE}", retries=50)

    request = gate.folder.read_request()
    assert request is not None
    assert (request.tag, request.requested_by) == (_STABLE, admin.email)


@pytest.mark.asyncio
async def test_without_an_updater_nothing_can_be_started(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.folder.write_heartbeat(
        Heartbeat(version="0.2.0", beat_at=datetime.now(UTC) - timedelta(minutes=10))
    )
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        await browser.should_see("No updater runs on the server")
        assert browser.find(kind=ui.code).elements.pop().content == UPDATER_INSTALL_COMMAND
        await browser.should_see(f"OpenScientist {_STABLE} is available")
        await browser.should_not_see("Update when quiet")


@pytest.mark.asyncio
async def test_a_failed_update_shows_its_reason_and_log(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.folder.write_status(
        UpdateStatus(
            "a1",
            _STABLE,
            Phase.FAILED,
            "The deployment failed.",
            "pull failed\n",
            datetime.now(UTC),
        )
    )
    _releases(monkeypatch)
    async with _open(admin) as browser:
        await browser.should_see(f"The update to {_STABLE} failed")
        await browser.should_see("The site runs the version it ran before.")
        await browser.should_see("pull failed")
        await browser.should_see(f"OpenScientist {__version__} is the newest stable release.")


@pytest.mark.asyncio
async def test_an_unreachable_github_is_reported(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fetch() -> list[Release]:
        raise ReleaseCheckError("GitHub could not be reached: no route")

    monkeypatch.setattr(updates_panel, "fetch_releases", fetch)
    async with _open(admin) as browser:
        await browser.should_see("Could not check for updates")
        await browser.should_see("GitHub could not be reached: no route")


@pytest.mark.asyncio
async def test_air_gap_offers_nothing(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch, test_engine: AsyncEngine
) -> None:
    await set_admin_settings_row(test_engine, airgapped=True)
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        await browser.should_see("Updates need internet access")
        await browser.should_not_see(_STABLE)


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def _revoke_admin(admin: _Admin, test_engine: AsyncEngine) -> None:
    async with AsyncSession(test_engine) as session:
        user_id = select(User.id).where(User.email == admin.email).scalar_subquery()
        await session.execute(delete(Administrator).where(Administrator.user_id == user_id))
        await session.commit()


@pytest.mark.asyncio
async def test_revoked_admin_cannot_open_updates(
    admin: _Admin, gate: UpdateGate, test_engine: AsyncEngine
) -> None:
    await _revoke_admin(admin, test_engine)
    async with _open(admin) as browser:
        await browser.should_see("Your admin session is no longer valid.")
        await browser.should_not_see("Check for updates")


@pytest.mark.asyncio
async def test_missing_settings_shows_an_error(
    admin: _Admin, gate: UpdateGate, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as session:
        await session.execute(delete(AdminSettings))
        await session.commit()
    async with _open(admin) as browser:
        await browser.should_see("Failed to load settings. Check server logs.")
        await browser.should_not_see("Update now")


@pytest.mark.asyncio
async def test_unacknowledged_update_shows_why_it_did_not_start(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.notice = "The updater did not answer the request to update to " + _STABLE + "."
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        await browser.should_see("The update did not start")
        await browser.should_see(gate.notice)
        await browser.should_see("Update now")


@pytest.mark.asyncio
async def test_completed_update_shows_success_and_releases_controls(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert gate.update_now(_STABLE, admin.email)
    request = gate.folder.read_request()
    assert request is not None
    gate.folder.write_status(
        UpdateStatus(request.id, _STABLE, Phase.SUCCEEDED, "", "", datetime.now(UTC))
    )
    _releases(monkeypatch, _release(_BETA, prerelease=True))
    async with _open(admin) as browser:
        await browser.should_see(f"Updated to {_STABLE}")
        await browser.should_see("The update finished at")
        await browser.should_not_see(f"Updating to {_STABLE}")


@pytest.mark.asyncio
async def test_old_outcome_is_hidden_while_new_request_waits(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert gate.update_now(_STABLE, admin.email)
    gate.folder.write_status(
        UpdateStatus("older-request", _STABLE, Phase.FAILED, "Old failure", "", datetime.now(UTC))
    )
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        await browser.should_see("Waiting for the updater to pick the request up.")
        await browser.should_not_see("Old failure")
        await browser.should_not_see("Update now")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "message"),
    [
        (Phase.STARTED, "The updater is checking the release."),
        (Phase.DEPLOYING, "The updater is downloading and starting the release."),
    ],
)
async def test_pending_update_reports_updater_progress(
    admin: _Admin,
    gate: UpdateGate,
    monkeypatch: pytest.MonkeyPatch,
    phase: Phase,
    message: str,
) -> None:
    assert gate.update_now(_STABLE, admin.email)
    request = gate.folder.read_request()
    assert request is not None
    gate.folder.write_status(UpdateStatus(request.id, _STABLE, phase, "", "", datetime.now(UTC)))
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        await browser.should_see(message)
        await browser.should_not_see("Update now")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["Update when quiet", "Update and restart", "Cancel"])
async def test_revoked_admin_cannot_change_update_request(
    admin: _Admin,
    gate: UpdateGate,
    monkeypatch: pytest.MonkeyPatch,
    test_engine: AsyncEngine,
    action: str,
) -> None:
    _releases(monkeypatch, _release(_STABLE))
    if action == "Cancel":
        assert gate.update_when_quiet(_STABLE, admin.email)
    waiting = gate.folder.read_waiting()
    async with _open(admin) as browser:
        if action == "Update and restart":
            browser.find(kind=ui.button, content="Update now").click()
            await browser.should_see(f"Update to {_STABLE} now?")
        await _revoke_admin(admin, test_engine)
        browser.find(kind=ui.button, content=action).click()
        await browser.should_see("Your admin session is no longer valid.", retries=50)
        assert gate.folder.read_waiting() == waiting
        assert gate.folder.read_request() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["Update when quiet", "Update and restart"])
async def test_competing_admin_request_is_preserved(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        if action == "Update and restart":
            browser.find(kind=ui.button, content="Update now").click()
            await browser.should_see(f"Update to {_STABLE} now?")
        assert gate.update_now(_BETA, "other-admin@example.org")
        competing = gate.folder.read_request()
        browser.find(kind=ui.button, content=action).click()
        await browser.should_see("Another update is already pending.", retries=50)
        assert gate.folder.read_request() == competing
        assert gate.folder.read_waiting() is None


@pytest.mark.asyncio
async def test_waiting_update_can_restart_now_with_job_warning(
    admin: _Admin,
    gate: UpdateGate,
    monkeypatch: pytest.MonkeyPatch,
    test_engine: AsyncEngine,
) -> None:
    _releases(monkeypatch, _release(_STABLE))
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        jobs = [
            Job(research_question="A running analysis", status="running"),
            Job(research_question="An analysis awaiting feedback", status="awaiting_feedback"),
        ]
        session.add_all(jobs)
        await session.commit()
        job_ids = [job.id for job in jobs]
    try:
        assert gate.update_when_quiet(_STABLE, admin.email)
        async with _open(admin) as browser:
            browser.find(kind=ui.button, content="Update now").click()
            await browser.should_see("Updating now cancels 2 jobs")
            await browser.should_see("1 running or writing a report, 1 awaiting feedback")
            browser.find(kind=ui.button, content="Update and restart").click()
            await _wait_until(lambda: gate.folder.read_request() is not None)
            assert gate.folder.read_waiting() is None
            request = gate.folder.read_request()
            assert request is not None
            assert (request.tag, request.requested_by) == (_STABLE, admin.email)
            await browser.should_see(f"Updating to {_STABLE}", retries=50)
    finally:
        async with AsyncSession(test_engine) as session:
            await session.execute(delete(Job).where(Job.id.in_(job_ids)))
            await session.commit()


@pytest.mark.asyncio
async def test_beta_switch_persists_and_offers_beta(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    _releases(monkeypatch, _release(_STABLE), _release(_BETA, prerelease=True))
    async with _open(admin) as browser:
        browser.find(kind=ui.switch, content="Offer beta releases").click()
        await browser.should_see(f"OpenScientist {_BETA} is available", retries=50)
        await browser.should_see("Beta")
        assert (await current_admin_settings()).include_prereleases


@pytest.mark.asyncio
async def test_beta_switch_reports_missing_settings(
    admin: _Admin,
    gate: UpdateGate,
    monkeypatch: pytest.MonkeyPatch,
    test_engine: AsyncEngine,
) -> None:
    _releases(monkeypatch, _release(_STABLE))
    async with _open(admin) as browser:
        async with AsyncSession(test_engine) as session:
            await session.execute(delete(AdminSettings))
            await session.commit()
        browser.find(kind=ui.switch, content="Offer beta releases").click()
        await browser.should_see("The admin settings row is missing.", retries=50)
        await browser.should_see("Failed to load settings.", retries=50)


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [None, 0, -1])
async def test_feedback_wait_rejects_nonpositive_or_empty_values(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch, hours: float | None
) -> None:
    _releases(monkeypatch)
    async with _open(admin) as browser:
        browser.find(kind=ui.number).elements.pop().set_value(hours)
        browser.find(kind=ui.button, content="Save").click()
        await browser.should_see("Enter a number of hours above 0.")
        assert (await current_admin_settings()).update_feedback_wait_hours == 24


@pytest.mark.asyncio
async def test_feedback_wait_save_persists_and_refreshes(
    admin: _Admin, gate: UpdateGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    _releases(monkeypatch)
    async with _open(admin) as browser:
        original = browser.find(kind=ui.number).elements.pop()
        original.set_value(6)
        browser.find(kind=ui.button, content="Save").click()
        await browser.should_see("Settings saved.", retries=50)
        await _wait_until(lambda: original.is_deleted)
        assert browser.find(kind=ui.number).elements.pop().value == 6
        assert (await current_admin_settings()).update_feedback_wait_hours == 6


@pytest.mark.asyncio
async def test_feedback_wait_save_failure_keeps_the_form(
    admin: _Admin,
    gate: UpdateGate,
    monkeypatch: pytest.MonkeyPatch,
    test_engine: AsyncEngine,
) -> None:
    _releases(monkeypatch)
    async with _open(admin) as browser:
        original = browser.find(kind=ui.number).elements.pop()
        original.set_value(6)
        async with AsyncSession(test_engine) as session:
            await session.execute(delete(AdminSettings))
            await session.commit()
        browser.find(kind=ui.button, content="Save").click()
        await browser.should_see("The admin settings row is missing.", retries=50)
        assert not original.is_deleted
        assert original.value == 6
