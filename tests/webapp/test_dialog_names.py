"""The name a screen reader announces for each dialog, which is its visible title."""

import asyncio
import time
from pathlib import Path
from uuid import uuid4

import pytest
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation

from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.dialogs import render_delete_dialog
from openscientist.webapp_components.components.feedback import render_feedback_button
from openscientist.webapp_components.pages.api_keys import api_keys_page
from tests.db_outage import Forwarder


def _open_dialog_names(browser: SimulatedBrowser) -> list[str]:
    """The text inside each open dialog that its ``aria-labelledby`` points at."""
    assert browser.client is not None
    dialogs = [e for e in browser.client.elements.values() if isinstance(e, ui.dialog) and e.value]
    names = []
    for dialog in dialogs:
        [title] = [
            e
            for e in dialog.descendants()
            if isinstance(e, ui.label) and e.html_id == dialog.props.get("aria-labelledby")
        ]
        names.append(title.text)
    return names


@pytest.mark.asyncio
async def test_the_dialogs_of_an_api_key_are_named(database: Forwarder, admin_token: str) -> None:
    async with user_simulation(root=api_keys_page) as browser:
        browser.http_client.cookies.set("session_token", admin_token)
        await browser.open("/")
        await browser.should_see(marker="open-create-key", retries=50)
        browser.find(marker="open-create-key").click()
        assert _open_dialog_names(browser) == ["Create API Key"]

        browser.find(kind=ui.input, content="Key Name").type("ci-pipeline")
        browser.find(marker="create-key").click()
        await browser.should_see("API Key Created", retries=50)
        assert _open_dialog_names(browser) == ["API Key Created"]


@pytest.mark.asyncio
async def test_the_feedback_dialog_is_named() -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        assert _open_dialog_names(browser) == ["Send feedback"]


@pytest.mark.asyncio
async def test_a_dialog_redrawn_as_it_opens_keeps_its_name(
    database: Forwarder, tmp_path: Path
) -> None:
    def page() -> None:
        dialog = render_delete_dialog(str(uuid4()), JobManager(jobs_dir=tmp_path))
        ui.button("Remove job", on_click=dialog.open)

    async with user_simulation(root=page) as browser:
        await browser.open("/")
        for _ in range(2):
            [dialog] = browser.find(kind=ui.dialog).elements
            browser.find("Remove job").click()
            deadline = time.monotonic() + 5
            while not dialog.value:
                assert time.monotonic() < deadline, "the dialog did not open"
                await asyncio.sleep(0.02)
            assert _open_dialog_names(browser) == ["Delete job"]
            dialog.close()
