"""Dataset access settings and removal notices."""

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import AdminSettingChange, AdminSettings
from openscientist.database.session import get_admin_session
from openscientist.datasets import grant_dataset
from openscientist.webapp_components.pages.admin import admin_page
from tests.webapp import test_admin_datasets_panel as datasets_tests
from tests.webapp.conftest import tick

admin = datasets_tests.admin
grace = datasets_tests.grace
registered = datasets_tests.registered


@pytest_asyncio.fixture(autouse=True)
async def restore_rule(test_engine: AsyncEngine) -> AsyncIterator[None]:
    async with AsyncSession(test_engine) as session:
        previous = await session.scalar(select(AdminSettings.dataset_access))
        await session.execute(update(AdminSettings).values(dataset_access="all_granted"))
        await session.commit()
    yield
    async with AsyncSession(test_engine) as session:
        await session.execute(update(AdminSettings).values(dataset_access=previous))
        await session.commit()


@pytest.mark.asyncio
async def test_radio_saves_the_rule_and_its_history(
    admin: tuple[UUID, str], test_engine: AsyncEngine
) -> None:
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin[1])
        await browser.open("/")
        await browser.should_see(ui.radio, retries=50)
        radio = browser.find(ui.radio).elements.pop()
        assert radio.value == "all_granted"
        radio.set_value("picked")
        browser.find(
            kind=ui.button,
            content="Save",
        ).click()
        await datasets_tests._until(
            lambda: "Settings saved." in browser.notify.messages, "settings save"
        )
        async with AsyncSession(test_engine) as session:
            assert await session.scalar(select(AdminSettings.dataset_access)) == "picked"
            changes = (
                await session.scalars(
                    select(AdminSettingChange).where(AdminSettingChange.changed_by == admin[0])
                )
            ).all()
            assert [(change.setting, change.old_value, change.new_value) for change in changes] == [
                ("Dataset access rule", "all_granted", "picked")
            ]
            await session.execute(
                delete(AdminSettingChange).where(AdminSettingChange.changed_by == admin[0])
            )
            await session.commit()


@pytest.mark.parametrize("tab, expected", [("Settings", "Settings"), ("unknown", "Users")])
@pytest.mark.asyncio
async def test_admin_tab_query(admin: tuple[UUID, str], tab: str, expected: str) -> None:
    async with user_simulation(root=admin_page) as browser:
        browser.http_client.cookies.set("session_token", admin[1])
        await browser.open(f"/?tab={tab}")
        await browser.should_see(ui.radio, retries=50)
        panels = browser.find(ui.tab_panels).elements.pop()
        assert panels.value == expected


@pytest.mark.parametrize("rule", ["all_granted", "picked"])
@pytest.mark.asyncio
async def test_rule_line_and_removal_notice(
    admin: tuple[UUID, str],
    registered: datasets_tests._Registered,
    grace: UUID,
    test_engine: AsyncEngine,
    rule: str,
) -> None:
    async with AsyncSession(test_engine) as session:
        await session.execute(update(AdminSettings).values(dataset_access=rule))
        await session.commit()
    async with get_admin_session() as session:
        await grant_dataset(session, registered.id, grace, admin[0])
    async with datasets_tests._panel(admin) as browser:
        await browser.should_see(
            "Authors pick the datasets of each job."
            if rule == "picked"
            else "Every job gets all the datasets its author has access to."
        )
        link = browser.find(kind=ui.link, content="Change it in Settings").elements.pop()
        assert link.props["href"] == "/admin?tab=Settings"
        row = await datasets_tests._row_of(browser, registered.slug)
        tick(browser, "datasets", row)
        browser.find(marker="dataset-access").click()
        holders = await datasets_tests._rows_once(
            browser,
            "dataset-holders",
            lambda rows: any(row["id"] == str(grace) for row in rows),
        )
        tick(browser, "dataset-holders", next(row for row in holders if row["id"] == str(grace)))
        browser.find(marker="remove-access").click()
        await browser.should_see(f"Remove Grace's access to {registered.name}?", retries=50)
        notice = (
            "Jobs shared with Grace that use this dataset are hidden from them "
            "until they get access again."
        )
        if rule == "picked":
            await browser.should_see(notice)
        else:
            await browser.should_not_see(notice)
