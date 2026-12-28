"""The login cookie is the web's only credential.

The copy of the signed-in user that NiceGUI keeps per browser, and the cookie
that carries its session id, must not sign anyone in on their own, and the
middleware that signs that cookie keeps it off plain HTTP.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.auth import middleware
from openscientist.database.models import Job, Session, User
from openscientist.settings import clear_settings_cache
from openscientist.webapp_components.artifact_routes import router as job_router
from openscientist.webapp_components.share_routes import router as share_router
from tests.db_outage import Forwarder
from tests.helpers import isolate_nicegui_app_setup
from tests.page_request import page_request_storage

_PLOT = b"\x89PNG\r\n\x1a\ncookie-auth-plot"


@pytest_asyncio.fixture
async def visitor_login(test_engine: AsyncEngine) -> AsyncIterator[tuple[User, str]]:
    """A user and the id of their live database session, committed so the
    app's own admin login sees them."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(
            email=f"cookie-{uuid4().hex}@cookie.test",
            name="Cookie Visitor",
            is_approved=True,
        )
        db.add(user)
        await db.flush()
        login, login_token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield user, login_token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


def _stored_browser(monkeypatch: pytest.MonkeyPatch, user: User, token: str) -> None:
    """The per-browser copy NiceGUI keeps for a signed-in browser."""
    storage: dict[str, object] = {
        "session_token": token,
        "user_id": str(user.id),
        "authenticated": True,
    }
    monkeypatch.setattr(middleware, "app", SimpleNamespace(storage=SimpleNamespace(user=storage)))


def _visit_page(monkeypatch: pytest.MonkeyPatch, cookies: dict[str, str]) -> None:
    """Make the page being built answer a request carrying ``cookies``."""
    ui = MagicMock()
    ui.context.client.request.cookies = cookies
    ui.context.client.request.url.path = "/jobs"
    ui.context.client.request.url.query = ""
    ui.context.client.page.response_timeout = 5.0
    monkeypatch.setattr(middleware, "ui", ui)
    monkeypatch.setattr(middleware, "storage", page_request_storage(ui.context.client.request))


@pytest_asyncio.fixture
async def owned_job_with_plot(
    test_engine: AsyncEngine,
    visitor_login: tuple[User, str],
    tmp_path: Path,
) -> AsyncIterator[Job]:
    """The visitor's committed job and its plot on disk, so a real per-request
    session sees the job the way the web's does."""
    user, _ = visitor_login
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        job = Job(owner_id=user.id, research_question="Cookie auth", status="completed")
        db.add(job)
        await db.commit()
        await db.refresh(job)
    (tmp_path / str(job.id) / "provenance").mkdir(parents=True)
    (tmp_path / str(job.id) / "provenance" / "plot.png").write_bytes(_PLOT)
    yield job
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.commit()


def _web_app() -> FastAPI:
    """The /web routers on the app's real per-request sessions."""
    app = FastAPI()
    app.include_router(job_router)
    app.include_router(share_router)
    return app


def _jobs_manager(jobs_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(jobs_dir=jobs_dir)


@pytest.mark.asyncio
async def test_a_page_without_the_login_cookie_stays_signed_out_even_with_a_stored_token(
    database: Forwarder, visitor_login: tuple[User, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The browser's NiceGUI storage still holds a valid token, but without
    the login cookie the page must not run."""
    user, token = visitor_login
    _stored_browser(monkeypatch, user, token)
    _visit_page(monkeypatch, {"session": "browser-id"})

    ran = False

    async def page() -> None:
        nonlocal ran
        ran = True

    result = await middleware.require_auth(page)()

    assert not ran
    assert result.status_code == 303
    assert result.headers["location"] == "/login?next=/jobs"


@pytest.mark.asyncio
async def test_a_page_with_the_valid_login_cookie_still_reaches_the_page(
    database: Forwarder, visitor_login: tuple[User, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cookie alone signs the page in, and the token itself never enters
    the per-browser storage."""
    user, token = visitor_login
    storage: dict[str, object] = {}
    monkeypatch.setattr(middleware, "app", SimpleNamespace(storage=SimpleNamespace(user=storage)))
    _visit_page(monkeypatch, {"session": "browser-id", "session_token": token})

    ran = False

    async def page() -> None:
        nonlocal ran
        ran = True

    await middleware.require_auth(page)()

    assert ran
    assert "session_token" not in storage
    assert storage["user_id"] == str(user.id)
    assert storage["authenticated"] is True
    middleware.ui.navigate.to.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_web_routes_are_not_signed_in_with_the_nicegui_cookie_alone(
    visitor_login: tuple[User, str],
    owned_job_with_plot: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The storage holds the signed-in user, but without the login cookie the
    job and share routes must refuse."""
    user, token = visitor_login
    job = owned_job_with_plot
    _stored_browser(monkeypatch, user, token)
    app = _web_app()
    with patch("openscientist.web_app.get_job_manager", return_value=_jobs_manager(tmp_path)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.cookies.set("session", "browser-id")
            plot = await c.get(f"/web/jobs/{job.id}/files/provenance/plot.png")
            shares = await c.get(f"/web/shares/job/{job.id}")
    assert plot.status_code == 401
    assert shares.status_code == 401


@pytest.mark.asyncio
async def test_an_expired_login_cookie_is_refused_by_the_web_routes(
    visitor_login: tuple[User, str],
    owned_job_with_plot: Job,
    test_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired session is signed out on the /web routes even when the
    browser's storage still holds the user."""
    user, _ = visitor_login
    job = owned_job_with_plot
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        expired, expired_token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) - timedelta(days=1)
        )
        db.add(expired)
        await db.commit()
        token = expired_token
    _stored_browser(monkeypatch, user, token)
    app = _web_app()
    with patch("openscientist.web_app.get_job_manager", return_value=_jobs_manager(tmp_path)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.cookies.set("session_token", token)
            plot = await c.get(f"/web/jobs/{job.id}/files/provenance/plot.png")
            shares = await c.get(f"/web/shares/job/{job.id}")
    assert plot.status_code == 401
    assert shares.status_code == 401


@pytest.mark.asyncio
async def test_a_deleted_login_cookie_is_refused_by_the_web_routes(
    visitor_login: tuple[User, str],
    owned_job_with_plot: Job,
    test_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signed-out session's cookie is signed out on the /web routes even
    when the browser's storage still holds the user."""
    user, _ = visitor_login
    job = owned_job_with_plot
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        signed_out, signed_out_token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(signed_out)
        await db.commit()
        token = signed_out_token
        await db.delete(signed_out)
        await db.commit()
    _stored_browser(monkeypatch, user, token)
    app = _web_app()
    with patch("openscientist.web_app.get_job_manager", return_value=_jobs_manager(tmp_path)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.cookies.set("session_token", token)
            plot = await c.get(f"/web/jobs/{job.id}/files/provenance/plot.png")
            shares = await c.get(f"/web/shares/job/{job.id}")
    assert plot.status_code == 401
    assert shares.status_code == 401


@pytest.mark.asyncio
async def test_a_valid_login_cookie_still_signs_the_web_routes_in(
    visitor_login: tuple[User, str], owned_job_with_plot: Job, tmp_path: Path
) -> None:
    """The cookie alone signs the /web routes in, with no per-browser storage
    involved."""
    user, token = visitor_login
    job = owned_job_with_plot
    app = _web_app()
    with patch("openscientist.web_app.get_job_manager", return_value=_jobs_manager(tmp_path)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.cookies.set("session_token", token)
            plot = await c.get(f"/web/jobs/{job.id}/files/provenance/plot.png")
            shares = await c.get(f"/web/shares/job/{job.id}")
    assert plot.status_code == 200
    assert plot.content == _PLOT
    assert shares.status_code == 200
    assert shares.json() == {"shares": [], "total": 0}


def _session_cookie_flags(
    monkeypatch: pytest.MonkeyPatch, app_url: str, tmp_path: Path
) -> dict[str, object]:
    """The session middleware flags ``create_app`` hands to ``run_with`` for
    ``APP_URL``=``app_url``.

    ``run_with`` is intercepted, not called for real. The real one mutates
    NiceGUI's single global app, and once any earlier test has run a request
    through it, its middleware stack is already built and the call raises.
    """
    monkeypatch.setenv("APP_URL", app_url)
    clear_settings_cache()
    monkeypatch.setattr(web_app, "_state", web_app._AppState())
    isolate_nicegui_app_setup(monkeypatch)
    monkeypatch.setattr(web_app, "_register_openapi_docs", _noop)
    monkeypatch.setattr(web_app, "_register_health_endpoint", _noop)
    monkeypatch.setattr(web_app, "_register_robots_txt", _noop)
    monkeypatch.setattr(web_app, "_register_api_routes", _noop)
    monkeypatch.setattr(web_app, "_register_oauth_routes", _noop)
    monkeypatch.setattr(web_app, "_register_share_routes", _noop)
    monkeypatch.setattr(web_app, "_initialize_job_manager_runtime", _noop)
    monkeypatch.setattr(web_app, "_register_nicegui_static_files", _noop)
    monkeypatch.setattr(web_app, "_register_pwa_metadata", _noop)
    real = web_app.importlib.import_module
    monkeypatch.setattr(
        web_app.importlib,
        "import_module",
        lambda name, package=None: (
            None if name == "openscientist.webapp_components.pages" else real(name, package)
        ),
    )
    captured: dict[str, dict[str, object]] = {}

    def _capture_run_with(_host_app: FastAPI, **kwargs: object) -> None:
        captured["session"] = cast(dict[str, object], kwargs["session_middleware_kwargs"])

    monkeypatch.setattr(web_app.ui, "run_with", _capture_run_with)
    web_app.create_app(tmp_path / "jobs")
    return captured["session"]


def _noop(*_args: object, **_kwargs: object) -> None:
    pass


def test_the_session_cookie_is_https_only_for_an_https_app_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Behind https the app's session cookie must never travel over plain
    HTTP."""
    flags = _session_cookie_flags(monkeypatch, "https://os.example", tmp_path)
    assert flags.get("https_only") is True
    assert flags.get("same_site") == "lax"


def test_the_session_cookie_stays_plain_for_an_http_app_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An http APP_URL serves a plaintext staging, so Secure must stay off or
    the interface breaks there."""
    flags = _session_cookie_flags(monkeypatch, "http://os.local:8080", tmp_path)
    assert flags.get("https_only") is False
    assert flags.get("same_site") == "lax"


@pytest.mark.asyncio
async def test_cookie_has_256_random_bits_and_is_not_a_database_credential(
    database: Forwarder, db_session: AsyncSession, test_admin_user: User
) -> None:
    import base64
    import hashlib

    from sqlalchemy import select

    from openscientist.auth.fastapi_routes import redeem_review_token
    from tests.test_review_tokens import _create_review_token, _mock_admin_session

    plaintext, grant = await _create_review_token(db_session, test_admin_user)
    app = FastAPI()
    app.add_api_route("/review/{token}", redeem_review_token, methods=["POST"])
    with patch(
        "openscientist.auth.fastapi_routes.get_admin_session", _mock_admin_session(db_session)
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/review/{plaintext}", json={})
    cookie = response.cookies["session_token"]
    await db_session.refresh(grant)
    row = await db_session.scalar(select(Session).where(Session.user_id == grant.redeemed_by_id))
    assert row is not None
    assert cookie != str(row.id)
    assert len(base64.urlsafe_b64decode(cookie + "=" * (-len(cookie) % 4))) == 32
    assert row.token_hash == hashlib.sha256(cookie.encode()).hexdigest()
    assert await middleware.get_current_user(db_session, cookie) is not None
    assert await middleware.get_current_user(db_session, str(row.id)) is None
    assert await middleware.get_current_user(db_session, row.token_hash) is None
