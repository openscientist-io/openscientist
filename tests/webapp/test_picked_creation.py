from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.database.models import AdminSettings, Dataset, Job
from openscientist.database.session import get_admin_session
from openscientist.datasets import revoke_dataset
from openscientist.webapp_components.pages.new_job import _render_dataset_picker, new_job_page
from tests.admin_row import reset_admin_settings_row
from tests.test_dataset_creation import _held
from tests.test_job_manager import _new_manager
from tests.webapp import test_datasets_pages
from tests.webapp.test_admin_datasets_panel import _rows_once
from tests.webapp.test_datasets_pages import _Visitors

visitors = test_datasets_pages.visitors


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [False, True])
async def test_new_job_submits_picked_datasets(
    visitors: _Visitors, tmp_path: Path, test_engine: AsyncEngine, revoke: bool
) -> None:
    async with get_admin_session() as session:
        await session.execute(update(AdminSettings).values(dataset_access="picked"))
        dataset_id = await session.scalar(select(Dataset.id).where(Dataset.slug == visitors.slug))
        await session.commit()
    assert dataset_id is not None
    manager = _new_manager(tmp_path)
    try:
        with (
            patch("openscientist.web_app.get_job_manager", return_value=manager),
            patch(
                "openscientist.webapp_components.pages.new_job.check_provider_config",
                return_value=(True, "Anthropic", []),
            ),
            patch.object(manager, "start_job"),
            patch("nicegui.ui.navigate.to"),
        ):
            async with user_simulation(root=new_job_page) as browser:
                browser.http_client.cookies.set("session_token", visitors.reader)
                await browser.open("/")
                await browser.should_see("Add datasets", retries=50)
                browser.find(ui.textarea).type("Which cells are present?")
                browser.find(kind=ui.button, content="Add datasets").click()
                [row] = await _rows_once(browser, "dataset-picker", lambda rows: len(rows) == 1)
                browser.find(ui.table).trigger(
                    "selection", {"added": True, "rows": [row], "keys": [row["id"]]}
                )
                browser.find(kind=ui.button, content="Done").click()
                await browser.should_see("1 dataset picked")
                if revoke:
                    async with get_admin_session() as session:
                        await revoke_dataset(session, dataset_id, visitors.reader_id)
                browser.find(kind=ui.button, content="Start discovery").click()
                await browser.should_see(
                    "You no longer have access to Mouse liver atlas"
                    if revoke
                    else "created and started!",
                    retries=50,
                )
        async with get_admin_session() as session:
            jobs = list(
                await session.scalars(select(Job).where(Job.owner_id == visitors.reader_id))
            )
        if revoke:
            assert jobs == []
        else:
            assert len(jobs) == 1
            assert jobs[0].dataset_access == "picked"
            assert await _held(jobs[0].id) == {dataset_id}
    finally:
        await reset_admin_settings_row(test_engine)


@pytest.mark.asyncio
async def test_picker_pick_shown_clear_and_cancel(visitors: _Visitors) -> None:
    selected: dict[str, dict[str, object]] = {}
    async with user_simulation(
        root=partial(_render_dataset_picker, visitors.reader_id, selected)
    ) as browser:
        await browser.open("/")
        browser.find(kind=ui.button, content="Add datasets").click()
        [row] = await _rows_once(browser, "dataset-picker", lambda rows: len(rows) == 1)
        browser.find(kind=ui.button, content="Pick all shown").click()
        await browser.should_see(kind=ui.label, content="Add datasets")
        browser.find(kind=ui.button, content="Done").click()
        await browser.should_see("1 dataset picked")
        assert list(selected) == [row["id"]]
        browser.find(kind=ui.button, content="Change datasets").click()
        await browser.should_see(kind=ui.label, content="Add datasets")
        browser.find(kind=ui.switch, content="Picked only").click()
        await _rows_once(browser, "dataset-picker", lambda rows: len(rows) == 1)
        browser.find(kind=ui.button, content="Clear").click()
        await browser.should_see("No datasets available.", retries=50)
        browser.find(kind=ui.button, content="Cancel").click()
        await browser.should_see("1 dataset picked")
        assert list(selected) == [row["id"]]


@pytest.mark.asyncio
async def test_picker_keeps_choices_and_removable_chips(visitors: _Visitors) -> None:
    selected: dict[str, dict[str, object]] = {}
    async with user_simulation(
        root=partial(_render_dataset_picker, visitors.reader_id, selected)
    ) as browser:
        await browser.open("/")
        await browser.should_see("No datasets picked. The job reads only your uploads.")
        browser.find(kind=ui.button, content="Add datasets").click()
        [row] = await _rows_once(browser, "dataset-picker", lambda rows: len(rows) == 1)
        browser.find(ui.table).trigger(
            "selection", {"added": True, "rows": [row], "keys": [row["id"]]}
        )
        browser.find(kind=ui.button, content="Done").click()
        await browser.should_see("1 dataset picked")
        assert list(selected) == [row["id"]]
        browser.find(ui.chip).trigger("update:model-value", False)
        await browser.should_see("No datasets picked. The job reads only your uploads.")
        assert not selected
