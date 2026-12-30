"""The not found pages of a missing job and of an unknown address."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from nicegui import app, core, ui
from nicegui.client import Client
from nicegui.storage import set_storage_secret
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.exceptions import HTTPException

from openscientist import web_app
from openscientist.auth import middleware
from openscientist.database.models import Job, Session, User
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.db_outage import Forwarder
from tests.helpers import isolate_nicegui_app_setup
from tests.webapp.conftest import OpenBrowser, ServedPage


@pytest_asyncio.fixture
async def visitor(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """An approved user's live and expired sessions, and a job of someone else."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user, owner = (
            User(email=f"{name}-{uuid4().hex}@notfound.test", name=name, is_approved=True)
            for name in ("Visitor", "Owner")
        )
        db.add_all([user, owner])
        await db.flush()
        job = Job(owner_id=owner.id, research_question="A private question", status="completed")
        now = datetime.now(UTC)
        live, live_token = Session.issue(user_id=user.id, expires_at=now + timedelta(days=1))
        expired, expired_token = Session.issue(user_id=user.id, expires_at=now - timedelta(days=1))
        db.add_all([job, live, expired])
        await db.commit()
    yield {"live": live_token, "expired": expired_token, "hidden_job": str(job.id)}
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id.in_([user.id, owner.id])))
        await db.commit()


def _texts(client: Client) -> list[str]:
    return [
        element.text
        for element in client.elements.values()
        if isinstance(element, ui.label | ui.button)
    ]


@pytest.mark.asyncio
async def test_a_hidden_job_reads_exactly_like_a_missing_one(
    database: Forwarder,
    visitor: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(web_app._state, "job_manager", SimpleNamespace(jobs_dir=tmp_path))
    pages = []
    for job_id in (visitor["hidden_job"], str(uuid4()), "not-a-job-id"):

        async def build(job_id: str = job_id) -> None:
            await job_detail_page(job_id)

        _, texts = await served_page(visitor["live"], build, _texts)
        pages.append(texts)
    hidden, missing, malformed = pages
    assert hidden == missing == malformed
    assert {
        "Job not found",
        "It does not exist or you have no access to it.",
        "Back to Jobs",
        "Logout",
    } <= set(missing)


@pytest.fixture
def served_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """NiceGUI's app with the web app's error pages, a JSON route and static files."""
    isolate_nicegui_app_setup(monkeypatch)
    monkeypatch.setattr(core, "script_mode", False)
    monkeypatch.setattr(core, "root", None)
    monkeypatch.setattr(app.router, "routes", list(app.routes))
    app.config.add_run_config(
        reload=False,
        title="OpenScientist",
        viewport="width=device-width",
        favicon=None,
        dark=False,
        language=None,
        binding_refresh_interval=0.1,
        reconnect_timeout=3.0,
        message_history_length=100,
        tailwind=True,
        unocss=None,
        prod_js=True,
        show_welcome_message=False,
        markdown=False,
    )
    set_storage_secret("not-found-test")
    web_app._configure_nicegui_app()

    @app.get("/not-found-test/json")
    def missing_record() -> None:
        raise HTTPException(status_code=404, detail="Record not found")

    app.add_static_files("/not-found-test/files", str(tmp_path))
    before = set(Client.instances)
    yield
    for client_id in set(Client.instances) - before:
        Client.instances[client_id].delete()


async def _get(path: str, token: str | None = None) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={"session_token": token} if token else None,
    ) as browser:
        return await browser.get(path)


@pytest.mark.asyncio
@pytest.mark.usefixtures("served_app")
async def test_an_unknown_address_has_the_navigation_for_a_signed_in_visitor(
    database: Forwarder, visitor: dict[str, str]
) -> None:
    response = await _get("/no-such-page", visitor["live"])
    assert response.status_code == 404
    for text in ("Page not found", "Back to Jobs", "Logout"):
        assert text in response.text
    assert "HTTPException" not in response.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("served_app")
@pytest.mark.parametrize("session", [None, "expired"])
async def test_an_unknown_address_offers_a_signed_out_visitor_the_login_page(
    database: Forwarder, visitor: dict[str, str], session: str | None
) -> None:
    response = await _get("/no-such-page", visitor[session] if session else None)
    assert response.status_code == 404
    for text in ("Page not found", "Go to Sign In"):
        assert text in response.text
    assert "Logout" not in response.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("served_app")
@pytest.mark.parametrize("outage", [Forwarder.down, Forwarder.hang])
async def test_an_unknown_address_is_still_a_404_without_the_database(
    database: Forwarder, visitor: dict[str, str], outage: Callable[[Forwarder], None]
) -> None:
    outage(database)
    response = await _get("/no-such-page", visitor["live"])
    assert response.status_code == 404
    assert "Page not found" in response.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("served_app")
@pytest.mark.parametrize(
    ("path", "detail"),
    [
        ("/not-found-test/json", "Record not found"),
        ("/not-found-test/files/missing.png", "Not Found"),
    ],
)
async def test_routes_and_static_files_keep_their_json_404(path: str, detail: str) -> None:
    response = await _get(path)
    assert response.status_code == 404
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_a_cancelled_page_cancels_its_session_check(
    database: Forwarder, visitor: dict[str, str], browser_client: OpenBrowser
) -> None:
    client = await browser_client(visitor["live"], "/no-such-page")
    database.hang()
    before = set(middleware._abandoned_checks)

    async def build() -> None:
        with client:
            await middleware.load_signed_in_user()

    building = asyncio.create_task(build())
    await asyncio.sleep(0.2)
    building.cancel()
    with pytest.raises(asyncio.CancelledError):
        await building
    (abandoned,) = middleware._abandoned_checks - before
    database.down()
    await asyncio.wait({abandoned}, timeout=10)
    assert abandoned.done()


@pytest.mark.asyncio
async def test_an_unexpected_session_error_does_not_read_as_signed_out(
    browser_client: OpenBrowser, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_token: str) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr(middleware, "validate_session", broken)
    client = await browser_client("any-token", "/no-such-page")
    with client, pytest.raises(ValueError, match="unexpected"):
        await middleware.load_signed_in_user()
