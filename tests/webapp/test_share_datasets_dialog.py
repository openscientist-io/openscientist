"""The share dialog explains dataset restrictions."""

from datetime import UTC, datetime, timedelta

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from openscientist.database.models import Session
from openscientist.database.session import get_admin_session
from openscientist.webapp_components.components import dialogs
from tests import test_datasets
from tests.test_datasets import _People
from tests.test_datasets_picked import _atlas_held_by_alice
from tests.test_share_datasets import job_with_dataset, recipient_email

people = test_datasets.people


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["picked", "all_granted"])
@pytest.mark.parametrize("holds_dataset", [False, True])
async def test_public_switch_explains_dataset_restriction(
    people: _People, monkeypatch: pytest.MonkeyPatch, access: str, holds_dataset: bool
) -> None:
    dataset = await _atlas_held_by_alice(people) if holds_dataset else None
    job = await job_with_dataset(people, access, dataset)
    monkeypatch.setattr(dialogs, "get_current_user_id", lambda: str(people.alice))

    async def root() -> None:
        dialog = dialogs.render_share_dialog(str(job))
        await dialog.open()

    async with user_simulation(root=root) as browser:
        await browser.open("/")
        await browser.should_see("Share job", retries=50)
        public_switch = browser.find(ui.switch).elements.pop()
        assert public_switch.enabled == (access != "picked" or not holds_dataset)
        if access == "picked" and holds_dataset:
            await browser.should_see("It cannot be made public.")


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["picked", "all_granted"])
async def test_lookup_explains_missing_datasets(
    people: _People, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    dataset = await _atlas_held_by_alice(people)
    job = await job_with_dataset(people, access, dataset)
    email = await recipient_email(people.bob)
    async with get_admin_session() as session:
        login, token = Session.issue(
            user_id=people.alice, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        session.add(login)
        await session.commit()
    monkeypatch.setattr(dialogs, "get_current_user_id", lambda: str(people.alice))

    async def root() -> None:
        dialog = dialogs.render_share_dialog(str(job))
        await dialog.open()

    async with user_simulation(root=root) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        await browser.should_see("Share job", retries=50)
        browser.find(kind=ui.input, content="Email").type(email)
        browser.find(kind=ui.button, content="Add").click()
        await browser.should_see("Mouse liver atlas", retries=50)
        if access == "picked":
            await browser.should_see("job cannot be shared with them.")
        else:
            await browser.should_see("their chat questions run without that data.")
