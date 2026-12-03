"""The admin Updates tab: what it offers, and the update requests it writes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from packaging.version import Version
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Session, User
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
    monkeypatch.setattr(updates_panel, "_gate", lambda: update_gate)
    monkeypatch.setattr(updates_panel, "_checked", None)
    yield update_gate


def _releases(monkeypatch: pytest.MonkeyPatch, *releases: Release) -> None:
    async def fetch() -> list[Release]:
        return list(releases)

    monkeypatch.setattr(updates_panel, "fetch_releases", fetch)


@asynccontextmanager
async def _open(admin: _Admin) -> AsyncIterator[SimulatedBrowser]:
    async with user_simulation(root=render_updates_panel) as browser:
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
    resumed = AsyncMock()
    monkeypatch.setattr(updates_panel, "_start_queued_jobs", resumed)
    async with _open(admin) as browser:
        browser.find(kind=ui.button, content="Update when quiet").click()
        await browser.should_see(f"Waiting to update to {_STABLE}", retries=50)
        waiting = gate.folder.read_waiting()
        assert waiting is not None
        assert (waiting.tag, waiting.requested_by) == (_STABLE, admin.email)

        browser.find(kind=ui.button, content="Cancel").click()
        await browser.should_not_see(f"Waiting to update to {_STABLE}", retries=50)
    assert gate.folder.read_waiting() is None
    resumed.assert_awaited_once()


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
