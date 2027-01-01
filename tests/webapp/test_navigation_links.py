"""The navigation offers every page as a link and marks the current one."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from nicegui.testing.user_interaction import UserInteraction

from openscientist import web_app
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.common import OPENSCIENTIST_DOCS_URL
from openscientist.webapp_components.components.navigation import render_navigator
from openscientist.webapp_components.pages.admin import admin_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.skills_list import skills_page
from tests.webapp.conftest import ServedPage


def _navigations(client: Client) -> list[list[ui.button]]:
    """The entries of each labelled ``nav`` element on the page."""
    return [
        [entry for entry in element.descendants() if isinstance(entry, ui.button)]
        for element in client.elements.values()
        if element.tag == "nav" and element.props.get("aria-label")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "current"),
    [(jobs_page, []), (skills_page, ["/skills"]), (admin_page, ["/admin"])],
)
async def test_each_page_marks_its_own_entry(
    page: Callable[[], Awaitable[None]],
    current: list[str],
    admin_token: str,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    client, _ = await served_page(admin_token, page, lambda client: None)
    navigations = _navigations(client)
    assert len(navigations) == 2
    for entries in navigations:
        assert [e.props["href"] for e in entries if e.props.get("aria-current") == "page"] == (
            current
        )


@pytest.mark.asyncio
async def test_every_entry_but_logout_is_a_link() -> None:
    async with user_simulation(root=render_navigator) as browser:
        await browser.open("/")
        assert browser.client is not None
        navigations = _navigations(browser.client)
    assert len(navigations) == 2
    for entries in navigations:
        assert [(e.text, e.props.get("href"), e.props.get("target")) for e in entries] == [
            ("Skills", "/skills", None),
            ("Datasets", "/datasets", None),
            ("API keys", "/api-keys", None),
            ("Settings", "/settings", None),
            ("Docs", OPENSCIENTIST_DOCS_URL, "_blank"),
            ("Logout", None, None),
        ]


@pytest.mark.asyncio
async def test_the_phone_menu_closes_when_an_entry_is_used() -> None:
    async with user_simulation(root=render_navigator) as browser:
        await browser.open("/")
        (drawer,) = browser.find(ui.right_drawer).elements
        # The drawer stays on this page when Docs opens in another tab.
        (docs,) = [
            entry
            for entry in drawer.descendants()
            if isinstance(entry, ui.button) and entry.props.get("href") == OPENSCIENTIST_DOCS_URL
        ]
        drawer.show()
        UserInteraction(browser, {docs}, None).click()
        assert drawer.value is False
