"""The admin's Datasets tab registers, edits, versions, grants and deletes datasets."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import (
    Administrator,
    Dataset,
    DatasetGrant,
    DatasetVersion,
    Session,
    User,
)
from openscientist.database.session import get_admin_session
from openscientist.datasets import DatasetText, register_dataset
from openscientist.job_container.launcher_client import (
    DatasetMeasureResponse,
    LauncherError,
    LauncherNotFoundError,
    LauncherUnavailableError,
)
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


@dataclass(frozen=True)
class _Registered:
    id: UUID
    slug: str
    name: str


@pytest_asyncio.fixture
async def registered(admin: tuple[UUID, str]) -> _Registered:
    """A dataset the admin registered from a directory outside ``source``."""
    slug = f"atlas-{uuid4().hex[:8]}"
    measure: DatasetMeasureResponse = {
        "key": f"Atlas_{uuid4().hex[:8]}",
        "size_bytes": 1000,
        "file_count": 1,
        "entries": [],
    }
    async with get_admin_session() as session:
        dataset = await register_dataset(
            session,
            slug=slug,
            text=DatasetText(name="Liver atlas", description="Hepatocytes.", agent_notes=""),
            measure=measure,
            admin_id=admin[0],
        )
    return _Registered(dataset.id, slug, "Liver atlas")


@pytest_asyncio.fixture
async def grace(test_engine: AsyncEngine) -> AsyncIterator[UUID]:
    """A user who is no admin."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"grace-{uuid4().hex}@datasets.test", name="Grace", is_approved=True)
        db.add(user)
        await db.commit()
    yield user.id
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@asynccontextmanager
async def _panel(admin: tuple[UUID, str]) -> AsyncIterator[SimulatedBrowser]:
    async with user_simulation(root=render_datasets_panel) as browser:
        browser.http_client.cookies.set("session_token", admin[1])
        await browser.open("/")
        await browser.should_see("Register dataset", retries=50)
        yield browser


async def _row_of(browser: SimulatedBrowser, slug: str) -> dict[str, object]:
    rows = await _rows_once(
        browser, "datasets", lambda rows: any(row.get("slug") == slug for row in rows)
    )
    return next(row for row in rows if row.get("slug") == slug)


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


@pytest.mark.asyncio
async def test_an_admin_gives_a_user_access_and_removes_it(
    admin: tuple[UUID, str], registered: _Registered, grace: UUID, test_engine: AsyncEngine
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        browser.find(kind=ui.table, marker="datasets").trigger("grants", row)
        await browser.should_see(f"Access to {registered.name}", retries=50)
        browser.find(kind=ui.table, marker="dataset-candidates").trigger(
            "give", {"id": str(grace), "name": "Grace"}
        )
        await browser.should_see(f"Grace now has access to {registered.name}", retries=200)
        [holder] = await _rows_once(browser, "dataset-holders", lambda rows: len(rows) == 1)
        assert holder["id"] == str(grace)
        await _rows_once(
            browser,
            "datasets",
            lambda rows: any(
                row.get("slug") == registered.slug and row["users"] == 1 for row in rows
            ),
        )

        browser.find(kind=ui.table, marker="dataset-holders").trigger("revoke", holder)
        await browser.should_see("Remove Access", retries=50)
        browser.find(kind=ui.button, content="Remove access").click()
        await browser.should_see(f"Grace no longer has access to {registered.name}", retries=200)
        await _rows_once(browser, "dataset-holders", lambda rows: rows == [])

    async with AsyncSession(test_engine) as db:
        grants = await db.scalar(
            select(func.count()).where(DatasetGrant.dataset_id == registered.id)
        )
    assert grants == 0


@pytest.mark.asyncio
async def test_an_admin_adds_a_free_directory_as_the_next_version(
    admin: tuple[UUID, str], registered: _Registered, source: str
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        browser.find(kind=ui.table, marker="datasets").trigger("version", row)
        await browser.should_see(f"New Version of {registered.name}", retries=50)
        browser.find(kind=ui.button, content="Add version").click()
        await browser.should_see("Pick a directory", retries=50)
        directories = await _rows_once(
            browser, "dataset-directories", lambda rows: any(row["key"] == source for row in rows)
        )
        [directory] = [row for row in directories if row["key"] == source]
        browser.find(kind=ui.table, marker="dataset-directories").trigger(
            "selection", {"added": True, "rows": [directory], "keys": [source]}
        )
        browser.find(kind=ui.button, content="Add version").click()
        await browser.should_see(f"Version 2 of {registered.name} added", retries=200)
        await _rows_once(
            browser,
            "datasets",
            lambda rows: any(
                row.get("slug") == registered.slug
                and (row["version"], row["size"]) == (2, "4.2 MB")
                for row in rows
            ),
        )


@pytest.mark.asyncio
async def test_an_admin_edits_the_text_and_cannot_save_an_empty_name(
    admin: tuple[UUID, str], registered: _Registered
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        browser.find(kind=ui.table, marker="datasets").trigger("edit", row)
        await browser.should_see(f"Edit {registered.name}", retries=50)
        browser.find("Name").clear()
        browser.find(kind=ui.button, content="Save").click()
        await browser.should_see("The name must have 1 to", retries=50)
        browser.find("Name").type("Mouse liver atlas")
        browser.find(kind=ui.button, content="Save").click()
        await browser.should_see("Mouse liver atlas saved", retries=200)
        await _rows_once(
            browser,
            "datasets",
            lambda rows: any(
                row.get("slug") == registered.slug and row["name"] == "Mouse liver atlas"
                for row in rows
            ),
        )


@pytest.mark.asyncio
async def test_registering_refuses_a_missing_directory_and_a_bad_path_name(
    admin: tuple[UUID, str], source: str, test_engine: AsyncEngine
) -> None:
    async with _panel(admin) as browser:
        browser.find(kind=ui.button, content="Register dataset").click()
        await browser.should_see("Register Dataset", retries=50)
        browser.find(marker="register-dataset").click()
        await browser.should_see("Pick a directory", retries=50)
        directories = await _rows_once(
            browser, "dataset-directories", lambda rows: any(row["key"] == source for row in rows)
        )
        [directory] = [row for row in directories if row["key"] == source]
        browser.find(kind=ui.table, marker="dataset-directories").trigger(
            "selection", {"added": True, "rows": [directory], "keys": [source]}
        )
        browser.find("Name").type("Mouse liver atlas")
        browser.find("Description").type("Hepatocytes.")
        browser.find("Path name").clear().type("Mouse Atlas")
        await browser.should_see("Jobs see it read-only at /datasets/Mouse Atlas", retries=50)
        browser.find(marker="register-dataset").click()
        await browser.should_see("The path name must have", retries=50)

    async with AsyncSession(test_engine) as db:
        held = await db.scalar(select(DatasetVersion.id).where(DatasetVersion.source_key == source))
    assert held is None


@pytest.mark.parametrize(
    ("sources", "told"),
    [
        (
            LauncherUnavailableError("unavailable", "socket gone"),
            "Couldn't read the dataset source",
        ),
        ((False, []), "The launcher has no dataset source (DATASETS_ROOT)"),
    ],
)
@pytest.mark.asyncio
async def test_no_dialog_opens_without_a_readable_dataset_source(
    admin: tuple[UUID, str],
    monkeypatch: pytest.MonkeyPatch,
    sources: Exception | tuple[bool, list[str]],
    told: str,
) -> None:
    def dataset_sources() -> tuple[bool, list[str]]:
        if isinstance(sources, Exception):
            raise sources
        return sources

    monkeypatch.setattr(datasets_panel, "_dataset_sources", dataset_sources)
    async with _panel(admin) as browser:
        browser.find(kind=ui.button, content="Register dataset").click()
        await browser.should_see(told, retries=50)
        await browser.should_not_see("Register Dataset")


@pytest.mark.asyncio
async def test_a_directory_that_cannot_be_measured_is_shown_so_and_not_registered(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch, test_engine: AsyncEngine
) -> None:
    gone, broken = f"Gone_{uuid4().hex[:8]}", f"Broken_{uuid4().hex[:8]}"

    def measure(key: str) -> DatasetMeasureResponse:
        if key == gone:
            raise LauncherNotFoundError("not_found", "no such directory")
        raise LauncherError("io", "disk unreadable")

    monkeypatch.setattr(datasets_panel, "_dataset_sources", lambda: (True, [broken, gone]))
    monkeypatch.setattr(datasets_panel, "_measure", measure)
    async with _panel(admin) as browser:
        browser.find(kind=ui.button, content="Register dataset").click()
        directories = await _rows_once(browser, "dataset-directories", lambda rows: len(rows) == 2)
        assert {row["key"]: (row["size"], row["files"]) for row in directories} == {
            gone: ("removed", "removed"),
            broken: ("unknown", "unknown"),
        }
        for key, told in (
            (gone, f"{gone} is no longer in the dataset source"),
            (broken, f"Couldn't measure {broken}: disk unreadable"),
        ):
            [directory] = [row for row in directories if row["key"] == key]
            browser.find(kind=ui.table, marker="dataset-directories").trigger(
                "selection", {"added": True, "rows": [directory], "keys": [key]}
            )
            browser.find("Name").clear().type("Atlas")
            browser.find("Description").clear().type("Cells.")
            browser.find(marker="register-dataset").click()
            await browser.should_see(told, retries=200)
        assert browser.find(kind=ui.button, marker="register-dataset").elements.pop().enabled

    async with AsyncSession(test_engine) as db:
        held = await db.scalar(
            select(func.count()).where(DatasetVersion.source_key.in_([gone, broken]))
        )
    assert held == 0
