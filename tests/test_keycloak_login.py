"""Sign-in through a live Keycloak, from the login redirect to the session cookie."""

import re
import time
from collections.abc import Iterator
from html import unescape
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware
from testcontainers.core.container import DockerContainer  # type: ignore[import-untyped]

from openscientist.auth import fastapi_routes, oauth
from openscientist.database.models import OAuthAccount, Session, User
from openscientist.database.models.session import hash_session_token
from openscientist.settings import clear_settings_cache
from tests.helpers import fake_admin_session

pytestmark = pytest.mark.requires_docker

KEYCLOAK_IMAGE = (
    "quay.io/keycloak/keycloak:26.4"
    "@sha256:9409c59bdfb65dbffa20b11e6f18b8abb9281d480c7ca402f51ed3d5977e6007"
)
REALMS = Path(__file__).parent / "fixtures" / "keycloak"
APP_URL = "http://localhost:8765"
CLIENT_SECRET = "openscientist-test-secret"
STARTUP_SECONDS = 180.0


def _wait_for_realms(base_url: str) -> None:
    deadline = time.monotonic() + STARTUP_SECONDS
    pending = [f"{base_url}/realms/{path.stem}" for path in sorted(REALMS.glob("*.json"))]
    while pending:
        try:
            if httpx.get(f"{pending[0]}/.well-known/openid-configuration").is_success:
                pending.pop(0)
                continue
        except httpx.TransportError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"Keycloak served no {pending[0]} within {STARTUP_SECONDS} s")
        time.sleep(1)


@pytest.fixture(scope="module")
def keycloak() -> Iterator[str]:
    """The base URL of a Keycloak serving the realms under ``fixtures/keycloak``."""
    container = (
        DockerContainer(KEYCLOAK_IMAGE)
        .with_command("start-dev --import-realm")
        .with_volume_mapping(str(REALMS), "/opt/keycloak/data/import", "ro")
        .with_exposed_ports(8080)
    )
    with container:
        base_url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(8080)}"
        _wait_for_realms(base_url)
        yield base_url


async def _sign_in(
    monkeypatch: pytest.MonkeyPatch,
    db_session: AsyncSession,
    issuer: str,
    username: str,
    client_secret: str = CLIENT_SECRET,
) -> httpx.Response:
    """Sign ``username`` in through the issuer's login form and return the
    app's answer to the callback."""
    monkeypatch.setenv("APP_URL", APP_URL)
    monkeypatch.setenv("OIDC_ISSUER_URL", issuer)
    monkeypatch.setenv("OIDC_CLIENT_ID", "openscientist")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", client_secret)
    monkeypatch.setattr(oauth, "_oauth", None)
    clear_settings_cache()

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="keycloak-test")
    app.include_router(fastapi_routes.router)
    try:
        with patch.object(fastapi_routes, "get_admin_session", fake_admin_session(db_session)):
            async with (
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as web,
                httpx.AsyncClient() as browser,
            ):
                login = await web.get("/auth/oidc/login", params={"next": "/jobs/42"})
                assert login.status_code == 302, login.text
                form = await browser.get(login.headers["location"])
                action = re.search(r'action="([^"]+)"', form.text)
                assert action is not None, form.text
                # Keycloak marks its cookies Secure even on plain http, so httpx keeps them back
                cookies = "; ".join(
                    header.split(";", 1)[0] for header in form.headers.get_list("set-cookie")
                )
                submitted = await browser.post(
                    unescape(action[1]),
                    data={"username": username, "password": f"{username}-password"},
                    headers={"cookie": cookies},
                )
                assert submitted.status_code == 302, submitted.text
                callback = submitted.headers["location"]
                assert callback.startswith(f"{APP_URL}/auth/oidc/callback?"), callback
                return await web.get(callback.removeprefix(APP_URL))
    finally:
        clear_settings_cache()


async def _signed_in(db_session: AsyncSession, response: httpx.Response) -> OAuthAccount:
    """The OIDC account behind the session cookie ``response`` set."""
    session_row = (
        await db_session.execute(
            select(Session).where(
                Session.token_hash == hash_session_token(response.cookies["session_token"])
            )
        )
    ).scalar_one()
    return (
        await db_session.execute(
            select(OAuthAccount).where(
                OAuthAccount.user_id == session_row.user_id, OAuthAccount.provider == "oidc"
            )
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_a_verified_keycloak_user_signs_in_and_lands_on_the_page_asked_for(
    keycloak: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    response = await _sign_in(monkeypatch, db_session, f"{keycloak}/realms/science", "ada")

    assert response.status_code == 307
    assert response.headers["location"] == "/jobs/42"
    account = await _signed_in(db_session, response)
    assert account.provider_user_id == (
        f"{keycloak}/realms/science 5d0c8a4e-6b0f-4c39-9a51-0d6a3f0e2a11"
    )
    assert account.refresh_token
    user = (await db_session.execute(select(User).where(User.id == account.user_id))).scalar_one()
    assert (user.email, user.name) == ("ada@lab.example", "Ada Lovelace")


@pytest.mark.asyncio
async def test_a_keycloak_user_with_an_unverified_email_is_refused(
    keycloak: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    response = await _sign_in(monkeypatch, db_session, f"{keycloak}/realms/science", "bob")

    assert response.status_code == 303
    assert response.headers["location"] == (
        "/login?error=email_verification_required&next=/jobs/42"
    )
    assert "session_token" not in response.cookies


@pytest.mark.asyncio
async def test_an_email_kept_out_of_the_id_token_comes_from_the_userinfo_endpoint(
    keycloak: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """The science-userinfo realm maps the email claims to userinfo only."""
    response = await _sign_in(
        monkeypatch, db_session, f"{keycloak}/realms/science-userinfo", "grace"
    )

    assert response.status_code == 307
    account = await _signed_in(db_session, response)
    assert account.provider_user_id == (
        f"{keycloak}/realms/science-userinfo c47a9e05-1f3b-4d6e-8a2c-9b0d4e7f6a33"
    )
    assert (account.email, account.name) == ("grace@lab.example", "Grace Hopper")


@pytest.mark.asyncio
async def test_a_wrong_client_secret_fails_the_sign_in(
    keycloak: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    response = await _sign_in(
        monkeypatch,
        db_session,
        f"{keycloak}/realms/science",
        "ada",
        client_secret="not-the-secret",
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=oauth_failed&next=/jobs/42"
    assert "session_token" not in response.cookies
