"""The admin's Datasets tab registers a directory of the source and deletes a dataset."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Dataset, DatasetVersion, Session, User
from openscientist.job_container.launcher_client import DatasetMeasureResponse
from openscientist.webapp_components.pages import datasets_panel
from openscientist.webapp_components.pages.datasets_panel import render_datasets_panel
from tests.db_outage import Forwarder


@pytest_asyncio.fixture
async def admin(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[tuple[UUID, str]]:
    """A signed-in admin's id and session token, whose datasets the test deletes."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"admin-{uuid4().hex}@datasets.test", name="Admin", is_approved=True)
        db.add(user)
        await db.flush()
        login, token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([Administrator(user_id=user.id), login])
        await db.commit()
    yield user.id, token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Dataset).where(Dataset.created_by == user.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> str:
    """A launcher whose dataset source holds one directory."""
    key = f"Mouse_Liver_{uuid4().hex[:8]}"

    def measure(asked: str) -> DatasetMeasureResponse:
        return {"key": asked, "size_bytes": 4_200_000, "file_count": 7, "entries": ["a.h5ad"]}

    monkeypatch.setattr(datasets_panel, "_dataset_sources", lambda: (True, [key]))
    monkeypatch.setattr(datasets_panel, "_measure", measure)
    return key


async def _rows_once(
    browser: SimulatedBrowser, marker: str, holds: Callable[[list[dict[str, object]]], bool]
) -> list[dict[str, object]]:
    """The rows of the table marked ``marker`` once ``holds`` accepts them, as a
    reload runs after the notification shows. A table without rows is hidden."""
    deadline = time.monotonic() + 5
    while True:
        try:
            tables = browser.find(kind=ui.table, marker=marker).elements
        except AssertionError:
            tables = set()
        rows = [row for table in tables for row in table.rows]
        if holds(rows):
            return rows
        assert time.monotonic() < deadline, f"the table never changed: {rows}"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_an_admin_registers_a_directory_and_deletes_the_dataset(
    admin: tuple[UUID, str], source: str, test_engine: AsyncEngine
) -> None:
    slug = source.lower().replace("_", "-")
    async with user_simulation(root=render_datasets_panel) as browser:
        browser.http_client.cookies.set("session_token", admin[1])
        await browser.open("/")
        await browser.should_see("Register dataset", retries=50)
        browser.find(kind=ui.button, content="Register dataset").click()
        await browser.should_see("Register Dataset", retries=50)
        directories = await _rows_once(
            browser, "dataset-directories", lambda rows: any(row["key"] == source for row in rows)
        )
        [directory] = [row for row in directories if row["key"] == source]
        assert (directory["size"], directory["files"]) == ("4.2 MB", 7)
        browser.find(kind=ui.table, marker="dataset-directories").trigger(
            "selection", {"added": True, "rows": [directory], "keys": [source]}
        )
        browser.find("Name").type("Mouse liver atlas")
        browser.find("Description").type("Single-cell RNA-seq of mouse hepatocytes.")
        browser.find(marker="register-dataset").click()
        await browser.should_see("Mouse liver atlas registered", retries=200)
        rows = await _rows_once(
            browser, "datasets", lambda rows: any(row.get("slug") == slug for row in rows)
        )
        [row] = [row for row in rows if row.get("slug") == slug]
        assert (row["version"], row["size"], row["users"]) == (1, "4.2 MB", 0)

        browser.find(kind=ui.table, marker="datasets").trigger("delete", row)
        await browser.should_see("Delete Dataset", retries=50)
        delete_button = browser.find(kind=ui.button, content="Delete dataset").elements.pop()
        assert not delete_button.enabled
        browser.find(f"Type {slug} to confirm").type(slug)
        assert delete_button.enabled
        browser.find(kind=ui.button, content="Delete dataset").click()
        await browser.should_see("Mouse liver atlas deleted", retries=200)
        await _rows_once(
            browser, "datasets", lambda rows: all(row.get("slug") != slug for row in rows)
        )

    async with AsyncSession(test_engine) as db:
        held = await db.scalar(
            select(DatasetVersion.holds_source).where(DatasetVersion.source_key == source)
        )
    assert held is False
