"""The browser tab title each page sends."""

from collections.abc import Awaitable, Callable

import pytest
from nicegui.testing import user_simulation

from openscientist import web_app
from openscientist.webapp_components.pages.admin import admin_page
from openscientist.webapp_components.pages.docs import docs_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.login import login_page
from openscientist.webapp_components.pages.new_job import new_job_page
from tests.db_outage import Forwarder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "title"),
    [
        (jobs_page, "Jobs - OpenScientist"),
        (new_job_page, "New - OpenScientist"),
        (docs_page, "Docs - OpenScientist"),
        (admin_page, "Admin - OpenScientist"),
    ],
)
async def test_a_signed_in_page_names_itself_in_the_browser_tab(
    page: Callable[[], Awaitable[None]],
    title: str,
    database: Forwarder,
    admin_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_app._state, "job_manager", object())
    async with user_simulation(root=page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        assert browser.client is not None
        assert browser.client.title == title


@pytest.mark.asyncio
async def test_the_login_page_names_itself_in_the_browser_tab() -> None:
    async with user_simulation(root=login_page) as browser:
        await browser.open("/")
        assert browser.client is not None
        assert browser.client.title == "Login - OpenScientist"
