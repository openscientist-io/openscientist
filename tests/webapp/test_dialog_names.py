"""The name a screen reader announces for each dialog, which is its visible title."""

import asyncio
import time
from functools import partial
from pathlib import Path

import pytest
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.auth.middleware import require_auth
from openscientist.database.models import Administrator, Job
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.dialogs import open_delete_dialog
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
        assert _open_dialog_names(browser) == ["Create API key"]

        browser.find(kind=ui.input, content="Key name").type("ci-pipeline")
        browser.find(marker="create-key").click()
        await browser.should_see("API key created", retries=50)
        assert _open_dialog_names(browser) == ["API key created"]


@pytest.mark.asyncio
async def test_the_feedback_dialog_is_named() -> None:
    async with user_simulation(root=render_feedback_button) as browser:
        await browser.open("/")
        browser.find(kind=ui.button, content="Feedback").click()
        assert _open_dialog_names(browser) == ["Send feedback"]


@pytest.mark.asyncio
async def test_the_dialogs_deleting_a_job_are_named(
    database: Forwarder, admin_token: str, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner_id = await db.scalar(select(Administrator.user_id))
        job = Job(owner_id=owner_id, research_question="Named?", status="running")
        db.add(job)
        await db.commit()

    async def page() -> None:
        ui.button(
            "Remove job",
            on_click=partial(open_delete_dialog, str(job.id), JobManager(jobs_dir=tmp_path)),
        )

    async def names_become(names: list[str]) -> None:
        deadline = time.monotonic() + 5
        while _open_dialog_names(browser) != names:
            assert time.monotonic() < deadline, _open_dialog_names(browser)
            await asyncio.sleep(0.02)

    try:
        async with user_simulation(root=require_auth(page)) as browser:
            browser.http_client.cookies.set("session_token", admin_token)
            await browser.open("/")
            browser.find("Remove job").click()
            await names_become(["End or delete job"])
            browser.find(marker="bin-delete").click()
            await names_become(["Delete job"])
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Job).where(Job.id == job.id))
            await db.commit()
