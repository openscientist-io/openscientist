"""The login page honors a still-valid session cookie.

After a web restart wipes the per-browser storage, the only credential the
visitor still holds is the session cookie, the same one every protected page
re-validates at build time.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import app, ui
from nicegui.testing import user_simulation
from nicegui.testing.user_interaction import UserInteraction
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Session, User
from openscientist.settings import clear_settings_cache
from openscientist.webapp_components.pages.login import login_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import OpenBrowser


@pytest_asyncio.fixture
async def signed_in_visitor(test_engine: AsyncEngine) -> AsyncIterator[tuple[User, str]]:
    """An approved user with a live session, committed."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"login-{uuid4().hex}@page.test", name="Visitor", is_approved=True)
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


async def _build_login_page() -> Any:
    """Build the login page, awaiting its builder when it is async, and return its result."""
    result = login_page()
    if inspect.isawaitable(result):
        return await result
    return result


@pytest.mark.asyncio
async def test_the_login_page_repopulates_storage_from_a_valid_cookie(
    database: Forwarder,
    signed_in_visitor: tuple[User, str],
    browser_client: OpenBrowser,
) -> None:
    """A still-valid cookie signs the visitor back in after a web restart
    wiped the per-browser storage, instead of showing the form and minting a
    second session."""
    user, token = signed_in_visitor
    client = await browser_client(token, "/login?next=/jobs")
    with client:
        # The container's recreate wiped the per-browser storage.
        app.storage.user.clear()
        result = await _build_login_page()

    # The cookie alone repopulated the storage and the server steered the visitor on.
    assert app.storage.user["authenticated"] is True
    assert app.storage.user["user_id"] == str(user.id)
    assert app.storage.user["can_start_jobs"] is True
    assert result.status_code == 303
    assert result.headers["location"] == "/jobs"
    assert not [e for e in client.layout.descendants() if isinstance(e, ui.card)]


@pytest.mark.asyncio
async def test_the_login_page_shows_the_form_without_a_cookie(
    browser_client: OpenBrowser,
) -> None:
    """A visitor with no session cookie still gets the sign-in form."""
    client = await browser_client(None)
    with client:
        await _build_login_page()
    assert app.storage.user.get("authenticated") is None
    assert [e for e in client.layout.descendants() if isinstance(e, ui.card)]


@pytest.mark.asyncio
async def test_expired_sign_in_message() -> None:
    async with user_simulation(root=login_page) as browser:
        await browser.open("/?error=sign_in_expired")
        await browser.should_see("Your sign-in expired, please try again")


@pytest.mark.asyncio
async def test_unknown_sign_in_message_is_not_reflected() -> None:
    async with user_simulation(root=login_page) as browser:
        await browser.open("/?error=untrusted-message")
        await browser.should_not_see("untrusted-message")


@pytest.mark.asyncio
async def test_the_login_page_offers_the_oidc_login_under_its_display_name(
    browser_client: OpenBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator's Keycloak shows under the name the operator gave it."""
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://sso.example.org/realms/science")
    monkeypatch.setenv("OIDC_CLIENT_ID", "openscientist")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "oidc-secret")
    monkeypatch.setenv("OIDC_DISPLAY_NAME", "Keycloak")
    clear_settings_cache()
    try:
        client = await browser_client(None)
        with client:
            await _build_login_page()
        labels = [e.text for e in client.layout.descendants() if isinstance(e, ui.label)]
    finally:
        clear_settings_cache()
    assert "Continue with Keycloak" in labels


@pytest.fixture
def sign_in_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[dict[str, str]], None]]:
    """Configure exactly the given sign-in settings, whatever the environment holds."""

    def configure(values: dict[str, str]) -> None:
        for provider in ("GOOGLE", "GITHUB", "ORCID", "OIDC"):
            monkeypatch.delenv(f"{provider}_CLIENT_ID", raising=False)
        monkeypatch.delenv("OPENSCIENTIST_DEV_MODE", raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        clear_settings_cache()

    yield configure
    clear_settings_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "button", "route"),
    [
        (
            {"GOOGLE_CLIENT_ID": "id", "GOOGLE_CLIENT_SECRET": "secret"},
            "Continue with Google",
            "/auth/google/login",
        ),
        (
            {"GITHUB_CLIENT_ID": "id", "GITHUB_CLIENT_SECRET": "secret"},
            "Continue with GitHub",
            "/auth/github/login",
        ),
        (
            {"ORCID_CLIENT_ID": "id", "ORCID_CLIENT_SECRET": "secret"},
            "Continue with ORCID",
            "/auth/orcid/login",
        ),
        (
            {
                "OIDC_ISSUER_URL": "https://sso.example.org",
                "OIDC_CLIENT_ID": "id",
                "OIDC_CLIENT_SECRET": "secret",
                "OIDC_DISPLAY_NAME": "Keycloak",
            },
            "Continue with Keycloak",
            "/auth/oidc/login",
        ),
        ({"OPENSCIENTIST_DEV_MODE": "true"}, "Mock login (dev only)", "/auth/mock/login"),
        ({"OPENSCIENTIST_DEV_MODE": "true"}, "Mock admin login", "/auth/mock/admin-login"),
    ],
)
async def test_each_sign_in_button_leads_to_its_route_with_the_asked_page(
    sign_in_settings: Callable[[dict[str, str]], None],
    settings: dict[str, str],
    button: str,
    route: str,
) -> None:
    sign_in_settings(settings)
    async with user_simulation(root=login_page) as browser:

        @ui.page(route)
        def sign_in_route(next: str = "") -> None:
            ui.label(f"Signing in for {next}")

        await browser.open("/?next=/jobs")
        await browser.should_not_see("No authentication configured")
        (label,) = browser.find(button).elements
        clickable = next(e for e in label.ancestors() if isinstance(e, ui.button))
        UserInteraction(browser, {clickable}, button).click()
        await browser.should_see("Signing in for /jobs")
        assert browser.back_history[-1] == f"{route}?next=/jobs"


@pytest.mark.asyncio
async def test_a_refused_account_and_missing_sign_in_settings_are_both_shown(
    sign_in_settings: Callable[[dict[str, str]], None],
) -> None:
    sign_in_settings({})
    async with user_simulation(root=login_page) as browser:
        await browser.open("/?error=account_rejected")
        await browser.should_see("Account not approved")
        await browser.should_see("No authentication configured")
        await browser.should_not_see("Continue with")
