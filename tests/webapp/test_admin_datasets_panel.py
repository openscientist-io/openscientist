"""The admin's Datasets tab registers, edits, versions, grants and deletes
datasets, and downloads and registers catalog entries."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import dataset_downloads
from openscientist.database.models import (
    Administrator,
    Dataset,
    DatasetDownload,
    DatasetGrant,
    DatasetVersion,
    Session,
    User,
)
from openscientist.database.session import get_admin_session
from openscientist.datasets import Candidate, DatasetText, register_dataset
from openscientist.job_container.launcher_client import (
    CatalogEntry,
    CatalogState,
    DatasetMeasureResponse,
    LauncherError,
    LauncherNotFoundError,
    LauncherUnavailableError,
)
from openscientist.settings import get_settings
from openscientist.webapp_components.pages import datasets_panel
from openscientist.webapp_components.pages.datasets_panel import render_datasets_panel
from tests.db_outage import Forwarder
from tests.fake_catalog import FakeCatalog, catalog_entry
from tests.webapp.conftest import tick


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
        await db.execute(delete(DatasetDownload).where(DatasetDownload.requested_by == user.id))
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
        await browser.should_see(kind=ui.button, marker="open-register", retries=50)
        yield browser


async def _measured_directory(browser: SimulatedBrowser, key: str) -> dict[str, object]:
    """The picker's row of the directory ``key`` once its size is shown."""
    rows = await _rows_once(
        browser,
        "dataset-directories",
        lambda rows: any(row["key"] == key and row["size"] != "measuring…" for row in rows),
    )
    return next(row for row in rows if row["key"] == key)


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
        await browser.should_see(kind=ui.button, marker="open-register", retries=50)
        browser.find(kind=ui.button, marker="open-register").click()
        await browser.should_see("Register Dataset", retries=50)
        directory = await _measured_directory(browser, source)
        assert (directory["size"], directory["files"]) == ("4.0 MB", 7)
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
        assert (row["version"], row["size"], row["users"]) == (1, "4.0 MB", 0)

        tick(browser, "datasets", row)
        browser.find(marker="delete-dataset").click()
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


@pytest_asyncio.fixture
async def people(test_engine: AsyncEngine) -> AsyncIterator[dict[str, UUID]]:
    """Three users who are no admins, by name."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        users = [
            User(email=f"{name.lower()}-{uuid4().hex}@datasets.test", name=name, is_approved=True)
            for name in ("Grace", "Hedy", "Ida")
        ]
        db.add_all(users)
        await db.commit()
    yield {user.name: user.id for user in users}
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([user.id for user in users])))
        await db.commit()


async def _holders(test_engine: AsyncEngine, dataset_id: UUID) -> set[UUID]:
    async with AsyncSession(test_engine) as db:
        return set(
            await db.scalars(
                select(DatasetGrant.user_id).where(DatasetGrant.dataset_id == dataset_id)
            )
        )


async def _delete_user(test_engine: AsyncEngine, user_id: UUID) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


@pytest.mark.asyncio
async def test_an_admin_gives_ticked_users_access_and_removes_it(
    admin: tuple[UUID, str],
    registered: _Registered,
    people: dict[str, UUID],
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[tuple[str, UUID]] = []

    async def stop_runs(reason: str, *, dataset_id: UUID) -> None:
        stopped.append((reason, dataset_id))

    monkeypatch.setattr(datasets_panel, "_stop_runs", stop_runs)
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        tick(browser, "datasets", row)
        browser.find(marker="dataset-access").click()
        await browser.should_see(f"Access to {registered.name}", retries=50)
        await browser.should_see(kind=ui.table, marker="dataset-candidates", retries=50)
        await _delete_user(test_engine, people["Ida"])
        tick(
            browser,
            "dataset-candidates",
            *({"id": str(user_id), "name": name} for name, user_id in people.items()),
            {"id": str(admin[0]), "name": "Admin"},
            {"id": "no-id", "name": "Forged"},
        )
        browser.find(marker="give-access").click()
        await browser.should_see(f"2 users now have access to {registered.name}", retries=200)
        holders = await _rows_once(browser, "dataset-holders", lambda rows: len(rows) == 2)
        assert [holder["name"] for holder in holders] == ["Grace", "Hedy"]
        given = {people["Grace"], people["Hedy"]}
        assert await _holders(test_engine, registered.id) == given
        await _rows_once(
            browser,
            "datasets",
            lambda rows: any(
                row.get("slug") == registered.slug and row["users"] == 2 for row in rows
            ),
        )

        tick(browser, "dataset-holders", *holders, {"id": str(admin[0]), "name": "Admin"})
        browser.find(marker="remove-access").click()
        await browser.should_see(
            f"Remove the access of these 2 users to {registered.name}?", retries=50
        )
        await browser.should_see(kind=ui.item_label, content="Grace (grace-")
        await browser.should_not_see(kind=ui.item_label, content="Admin")
        await browser.should_see("Running jobs of theirs that use this dataset are stopped.")
        await _delete_user(test_engine, people["Hedy"])
        browser.find(kind=ui.button, content="Remove access").click()
        await browser.should_see(
            f"1 user no longer has access to {registered.name}. "
            'Could not remove the access of "Hedy"',
            retries=200,
        )
        await _rows_once(browser, "dataset-holders", lambda rows: rows == [])

    assert await _holders(test_engine, registered.id) == set()
    assert stopped == [
        (f"Stopped because access to the dataset {registered.name} was removed", registered.id)
    ]


@pytest.mark.asyncio
async def test_giving_access_to_users_who_are_all_gone_says_so(
    admin: tuple[UUID, str],
    registered: _Registered,
    people: dict[str, UUID],
    test_engine: AsyncEngine,
) -> None:
    async with _panel(admin) as browser:
        tick(browser, "datasets", await _row_of(browser, registered.slug))
        browser.find(marker="dataset-access").click()
        await browser.should_see(kind=ui.table, marker="dataset-candidates", retries=50)
        await _delete_user(test_engine, people["Ida"])
        tick(browser, "dataset-candidates", {"id": str(people["Ida"]), "name": "Ida"})
        browser.find(marker="give-access").click()
        await browser.should_see("No ticked user can be given access any more", retries=50)
        [table] = browser.find(kind=ui.table, marker="dataset-candidates").elements
        await _until(lambda: not table.selected, "the tick went away")
    assert await _holders(test_engine, registered.id) == set()


async def _grant(test_engine: AsyncEngine, dataset_id: UUID, user_id: UUID, admin: UUID) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(DatasetGrant(dataset_id=dataset_id, user_id=user_id, granted_by=admin))
        await db.commit()


async def _demote(test_engine: AsyncEngine, admin_id: UUID) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Administrator).where(Administrator.user_id == admin_id))
        await db.commit()


@pytest.mark.asyncio
async def test_a_user_given_access_by_another_admin_meanwhile_is_named(
    admin: tuple[UUID, str],
    registered: _Registered,
    people: dict[str, UUID],
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    find = datasets_panel.grantable_among

    async def find_then_grant_hedy(
        user_id: UUID, dataset_id: UUID, candidate_ids: Collection[str]
    ) -> list[Candidate]:
        found = await find(user_id, dataset_id, candidate_ids)
        await _grant(test_engine, dataset_id, people["Hedy"], admin[0])
        return found

    monkeypatch.setattr(datasets_panel, "grantable_among", find_then_grant_hedy)
    async with _panel(admin) as browser:
        tick(browser, "datasets", await _row_of(browser, registered.slug))
        browser.find(marker="dataset-access").click()
        await browser.should_see(kind=ui.table, marker="dataset-candidates", retries=50)
        ticked = [{"id": str(people[name]), "name": name} for name in ("Grace", "Hedy")]
        tick(browser, "dataset-candidates", *ticked)
        browser.find(marker="give-access").click()
        await browser.should_see(
            f'1 user now has access to {registered.name}. Could not give access to "Hedy"',
            retries=200,
        )
    assert await _holders(test_engine, registered.id) == {people["Grace"], people["Hedy"]}


@pytest.mark.asyncio
async def test_removing_access_that_is_already_gone_opens_no_dialog(
    admin: tuple[UUID, str],
    registered: _Registered,
    people: dict[str, UUID],
    test_engine: AsyncEngine,
) -> None:
    await _grant(test_engine, registered.id, people["Grace"], admin[0])
    async with _panel(admin) as browser:
        tick(browser, "datasets", await _row_of(browser, registered.slug))
        browser.find(marker="dataset-access").click()
        await browser.should_see(kind=ui.table, marker="dataset-holders", retries=50)
        holders = await _rows_once(browser, "dataset-holders", lambda rows: len(rows) == 1)
        [table] = browser.find(kind=ui.table, marker="dataset-holders").elements
        tick(browser, "dataset-holders", *holders)
        await _delete_user(test_engine, people["Grace"])
        browser.find(marker="remove-access").click()
        await _until(lambda: not table.selected and not table.rows, "the holder went away")
        await _rows_once(
            browser,
            "datasets",
            lambda rows: any(
                row.get("slug") == registered.slug and row["users"] == 0 for row in rows
            ),
        )
        await browser.should_not_see(kind=ui.button, content="Remove access")


@pytest.mark.parametrize("confirming", [False, True])
@pytest.mark.asyncio
async def test_a_demoted_admin_removes_no_access(
    admin: tuple[UUID, str],
    registered: _Registered,
    people: dict[str, UUID],
    test_engine: AsyncEngine,
    confirming: bool,
) -> None:
    await _grant(test_engine, registered.id, people["Grace"], admin[0])
    async with _panel(admin) as browser:
        tick(browser, "datasets", await _row_of(browser, registered.slug))
        browser.find(marker="dataset-access").click()
        await browser.should_see(kind=ui.table, marker="dataset-holders", retries=50)
        holders = await _rows_once(browser, "dataset-holders", lambda rows: len(rows) == 1)
        tick(browser, "dataset-holders", *holders)
        if confirming:
            browser.find(marker="remove-access").click()
            await browser.should_see(f"Remove Grace's access to {registered.name}?", retries=50)
        await _demote(test_engine, admin[0])
        if confirming:
            browser.find(kind=ui.button, content="Remove access").click()
        else:
            browser.find(marker="remove-access").click()
        await browser.should_see("Your admin session is no longer valid", retries=50)
    assert await _holders(test_engine, registered.id) == {people["Grace"]}


@pytest.mark.asyncio
async def test_a_demoted_admin_opens_no_dataset_dialog(
    admin: tuple[UUID, str], registered: _Registered, test_engine: AsyncEngine
) -> None:
    async with _panel(admin) as browser:
        tick(browser, "datasets", await _row_of(browser, registered.slug))
        await _demote(test_engine, admin[0])
        browser.find(marker="delete-dataset").click()
        await browser.should_see("Your admin session is no longer valid", retries=50)
        await browser.should_not_see(kind=ui.dialog)


_DATASET_BUTTONS = ("dataset-access", "add-version", "edit-dataset", "delete-dataset")


@pytest.mark.asyncio
async def test_the_dataset_buttons_need_exactly_one_ticked_dataset(
    admin: tuple[UUID, str], registered: _Registered
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)

        def enabled() -> set[bool]:
            return {
                browser.find(kind=ui.button, marker=marker).elements.pop().enabled
                for marker in _DATASET_BUTTONS
            }

        assert enabled() == {False}
        tick(browser, "datasets", row, {**row, "id": str(uuid4())})
        assert enabled() == {False}
        tick(browser, "datasets", row)
        assert enabled() == {True}


@pytest.mark.parametrize("marker", _DATASET_BUTTONS)
@pytest.mark.asyncio
async def test_acting_on_a_dataset_deleted_meanwhile_says_so(
    admin: tuple[UUID, str], registered: _Registered, test_engine: AsyncEngine, marker: str
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        tick(browser, "datasets", row)
        async with AsyncSession(test_engine) as db:
            await db.execute(
                update(Dataset)
                .where(Dataset.id == registered.id)
                .values(deleted_at=datetime.now(UTC), deleted_by=admin[0])
            )
            await db.commit()
        browser.find(marker=marker).click()
        await browser.should_see("The dataset was deleted", retries=50)
        await browser.should_not_see(kind=ui.dialog)
        await _rows_once(
            browser, "datasets", lambda rows: all(row["slug"] != registered.slug for row in rows)
        )


@pytest.mark.asyncio
async def test_an_admin_adds_a_free_directory_as_the_next_version(
    admin: tuple[UUID, str], registered: _Registered, source: str
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        tick(browser, "datasets", row)
        browser.find(marker="add-version").click()
        await browser.should_see(f"New Version of {registered.name}", retries=50)
        browser.find(kind=ui.button, content="Add version").click()
        await browser.should_see("Pick a directory", retries=50)
        directory = await _measured_directory(browser, source)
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
                and (row["version"], row["size"]) == (2, "4.0 MB")
                for row in rows
            ),
        )


@pytest.mark.asyncio
async def test_an_admin_edits_the_text_and_cannot_save_an_empty_name(
    admin: tuple[UUID, str], registered: _Registered
) -> None:
    async with _panel(admin) as browser:
        row = await _row_of(browser, registered.slug)
        tick(browser, "datasets", row)
        browser.find(marker="edit-dataset").click()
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
        browser.find(kind=ui.button, marker="open-register").click()
        await browser.should_see("Register Dataset", retries=50)
        browser.find(marker="register-dataset").click()
        await browser.should_see("Pick a directory", retries=50)
        directory = await _measured_directory(browser, source)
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
        browser.find(kind=ui.button, marker="open-register").click()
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
        browser.find(kind=ui.button, marker="open-register").click()
        directories = [
            await _measured_directory(browser, gone),
            await _measured_directory(browser, broken),
        ]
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


class _Walks:
    """A dataset source whose measures block until released, counting them."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.blocking = threading.Event()
        self._lock = threading.Lock()
        self.started: list[str] = []
        self.walking = 0
        self.most = 0

    def measure(self, key: str) -> DatasetMeasureResponse:
        with self._lock:
            self.started.append(key)
            self.walking += 1
            self.most = max(self.most, self.walking)
        try:
            if self.blocking.is_set():
                assert self.release.wait(10), "the test never released the measure"
        finally:
            with self._lock:
                self.walking -= 1
        return {"key": key, "size_bytes": 2048, "file_count": 1, "entries": []}


async def _until(check: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, f"never {what}"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_the_picker_lists_at_once_walks_two_directories_at_a_time_and_stops_on_close(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [f"Dir_{number:02d}_{uuid4().hex[:6]}" for number in range(25)]
    walks = _Walks()
    walks.blocking.set()
    monkeypatch.setattr(datasets_panel, "_dataset_sources", lambda: (True, keys))
    monkeypatch.setattr(datasets_panel, "_measure", walks.measure)
    try:
        async with _panel(admin) as browser:
            browser.find(kind=ui.button, marker="open-register").click()
            rows = await _rows_once(browser, "dataset-directories", lambda rows: len(rows) == 10)
            assert {row["size"] for row in rows} == {"measuring…"}
            await _until(lambda: walks.walking == 2, "two walks started")
            await asyncio.sleep(0.2)
            assert walks.most == 2

            browser.find(kind=ui.button, content="Cancel").click()
            walks.release.set()
            await _until(lambda: walks.walking == 0, "the running walks ended")
            await asyncio.sleep(0.2)
            assert len(walks.started) == 2
    finally:
        walks.release.set()


@pytest.mark.asyncio
async def test_cancelling_while_the_directory_is_measured_registers_nothing(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch, test_engine: AsyncEngine
) -> None:
    key = f"Atlas_{uuid4().hex[:8]}"
    walks = _Walks()
    monkeypatch.setattr(datasets_panel, "_dataset_sources", lambda: (True, [key]))
    monkeypatch.setattr(datasets_panel, "_measure", walks.measure)
    try:
        async with _panel(admin) as browser:
            browser.find(kind=ui.button, marker="open-register").click()
            directory = await _measured_directory(browser, key)
            browser.find(kind=ui.table, marker="dataset-directories").trigger(
                "selection", {"added": True, "rows": [directory], "keys": [key]}
            )
            browser.find("Name").type("Atlas")
            browser.find("Description").type("Cells.")
            walks.blocking.set()
            confirm = browser.find(kind=ui.button, marker="register-dataset").elements.pop()
            browser.find(marker="register-dataset").click()
            await browser.should_see(f"Measuring {key}", retries=50)
            browser.find(kind=ui.button, content="Cancel").click()
            walks.release.set()
            await _until(lambda: confirm.enabled, "the measure ended")
            await asyncio.sleep(0.3)
            await browser.should_not_see("Atlas registered")
    finally:
        walks.release.set()

    async with AsyncSession(test_engine) as db:
        held = await db.scalar(select(func.count()).where(DatasetVersion.source_key == key))
    assert held == 0


@pytest.mark.asyncio
async def test_cancelling_while_the_directory_is_measured_adds_no_version(
    admin: tuple[UUID, str],
    registered: _Registered,
    monkeypatch: pytest.MonkeyPatch,
    test_engine: AsyncEngine,
) -> None:
    key = f"Atlas_v2_{uuid4().hex[:8]}"
    walks = _Walks()
    monkeypatch.setattr(datasets_panel, "_dataset_sources", lambda: (True, [key]))
    monkeypatch.setattr(datasets_panel, "_measure", walks.measure)
    try:
        async with _panel(admin) as browser:
            row = await _row_of(browser, registered.slug)
            tick(browser, "datasets", row)
            browser.find(marker="add-version").click()
            directory = await _measured_directory(browser, key)
            browser.find(kind=ui.table, marker="dataset-directories").trigger(
                "selection", {"added": True, "rows": [directory], "keys": [key]}
            )
            walks.blocking.set()
            confirm = browser.find(kind=ui.button, content="Add version").elements.pop()
            browser.find(kind=ui.button, content="Add version").click()
            await browser.should_see(f"Measuring {key}", retries=50)
            browser.find(kind=ui.button, content="Cancel").click()
            walks.release.set()
            await _until(lambda: confirm.enabled, "the measure ended")
            await asyncio.sleep(0.3)
            await browser.should_not_see(f"Version 2 of {registered.name} added")
    finally:
        walks.release.set()

    async with AsyncSession(test_engine) as db:
        versions = await db.scalar(
            select(func.count()).where(DatasetVersion.dataset_id == registered.id)
        )
    assert versions == 1


def _catalog(monkeypatch: pytest.MonkeyPatch, *entries: CatalogEntry) -> FakeCatalog:
    """A launcher answering the catalog with ``entries``, whose dialog refreshes quickly."""
    fake = FakeCatalog(*entries)
    monkeypatch.setattr(dataset_downloads, "LauncherClient", fake)
    monkeypatch.setattr(dataset_downloads, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(datasets_panel, "_CATALOG_REFRESH_SECONDS", 0.05)
    return fake


async def _catalog_rows(
    browser: SimulatedBrowser, holds: Callable[[dict[str, dict[str, object]]], bool]
) -> dict[str, dict[str, object]]:
    """The Catalog dialog's rows by name once ``holds`` accepts them."""
    rows = await _rows_once(
        browser,
        "dataset-catalog",
        lambda rows: holds({str(row["name"]): row for row in rows}),
    )
    return {str(row["name"]): row for row in rows}


async def _open_catalog(browser: SimulatedBrowser) -> None:
    browser.find(kind=ui.button, marker="catalog").click()
    await browser.should_see("Dataset Catalog", retries=50)


async def _downloads_of(key: str) -> list[DatasetDownload]:
    async with get_admin_session() as session:
        return list(
            await session.scalars(select(DatasetDownload).where(DatasetDownload.catalog_key == key))
        )


async def _download_requested(key: str) -> DatasetDownload:
    """The one request for ``key``, which is committed only after the launcher
    has started and the dialog may already show progress."""
    deadline = time.monotonic() + 5
    while not (downloads := await _downloads_of(key)):
        assert time.monotonic() < deadline, f"no download of {key} was recorded"
        await asyncio.sleep(0.02)
    [download] = downloads
    return download


@pytest.mark.parametrize(
    ("available", "airgapped", "shown"),
    [(True, False, True), (False, False, False), (True, True, False)],
)
@pytest.mark.asyncio
async def test_the_catalog_button_shows_only_with_a_catalog_and_without_air_gap(
    admin: tuple[UUID, str],
    registered: _Registered,
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
    airgapped: bool,
    shown: bool,
) -> None:
    _catalog(monkeypatch, catalog_entry()).available = available
    monkeypatch.setenv("OPENSCIENTIST_AIRGAPPED", str(airgapped).lower())
    get_settings.cache_clear()
    try:
        async with _panel(admin) as browser:
            await _row_of(browser, registered.slug)
            if shown:
                await browser.should_see(kind=ui.button, marker="catalog", retries=1)
            else:
                await browser.should_not_see(kind=ui.button, marker="catalog", retries=1)
    finally:
        monkeypatch.delenv("OPENSCIENTIST_AIRGAPPED")
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_the_catalog_dialog_offers_each_entry_the_action_of_its_state(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = catalog_entry("Absent")
    downloading = catalog_entry("Downloading", state="downloading")
    failed = catalog_entry("Failed", state="failed")
    present = catalog_entry("Present", state="present")
    held = catalog_entry("Held", state="present")
    launcher = _catalog(monkeypatch, absent, downloading, failed, present, held)
    launcher.move(downloading["key"], "downloading", received_bytes=2048)
    launcher.move(failed["key"], "failed", error="connection refused")
    async with get_admin_session() as session:
        await register_dataset(
            session,
            slug=held["slug"],
            text=DatasetText(name="Held", description="Held.", agent_notes=""),
            measure={"key": held["key"], "size_bytes": 1, "file_count": 1, "entries": []},
            admin_id=admin[0],
        )

    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(browser, lambda rows: len(rows) == 5)

    assert {name: (row["action"], row["status"], row["error"]) for name, row in rows.items()} == {
        "Absent": ("download", "Not downloaded", ""),
        "Downloading": ("progress", "2.0 KB of 243.4 MB", ""),
        "Failed": ("download", "Failed", "connection refused"),
        "Present": ("register", "Downloaded", ""),
        "Held": ("registered", "Registered", ""),
    }
    assert (rows["Absent"]["source"], rows["Absent"]["release"], rows["Absent"]["licence"]) == (
        "example.org",
        "v2026-12-01",
        "CC BY 4.0",
    )
    assert (rows["Absent"]["download_size"], rows["Absent"]["disk_size"]) == (
        "243.4 MB",
        "667.6 MB",
    )


@pytest.mark.asyncio
async def test_a_download_from_the_dialog_shows_its_progress_and_ends_registered(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry()
    launcher = _catalog(monkeypatch, entry)
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        [row] = (await _catalog_rows(browser, lambda rows: len(rows) == 1)).values()
        browser.find(kind=ui.table, marker="dataset-catalog").trigger("download", row)
        await _catalog_rows(browser, lambda rows: rows[entry["name"]]["action"] == "progress")
        download = await _download_requested(entry["key"])
        assert (download.state, download.requested_by) == ("running", admin[0])

        launcher.move(entry["key"], "downloading", received_bytes=1024)
        await _catalog_rows(
            browser,
            lambda rows: rows[entry["name"]]["status"] == "1.0 KB of 243.4 MB",
        )
        launcher.move(entry["key"], "present")
        await _catalog_rows(browser, lambda rows: rows[entry["name"]]["action"] == "registered")
        browser.find(kind=ui.button, content="Close").click()
        await _row_of(browser, entry["slug"])

    [download] = await _downloads_of(entry["key"])
    assert download.state == "registered"


@pytest.mark.parametrize(
    ("moved", "free_bytes", "told"),
    [
        ("downloading", None, "MONDO disease ontology is already downloading"),
        ("present", None, "MONDO disease ontology is already downloaded"),
        (
            None,
            1_000_000,
            "Not enough free space for MONDO disease ontology. It needs 667.6 MB "
            "plus the launcher's reserve, and 976.6 KB is free.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_download_says_why_and_records_nothing(
    admin: tuple[UUID, str],
    monkeypatch: pytest.MonkeyPatch,
    moved: CatalogState | None,
    free_bytes: int | None,
    told: str,
) -> None:
    entry = catalog_entry()
    launcher = _catalog(monkeypatch, entry)
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        [row] = (await _catalog_rows(browser, lambda rows: len(rows) == 1)).values()
        if moved is not None:
            launcher.move(entry["key"], moved)
        if free_bytes is not None:
            launcher.free_bytes = free_bytes
        browser.find(kind=ui.table, marker="dataset-catalog").trigger("download", row)
        await browser.should_see(told, retries=200)
    assert launcher.downloads == []
    assert await _downloads_of(entry["key"]) == []


@pytest.mark.asyncio
async def test_register_in_the_dialog_registers_a_present_entry_as_a_new_dataset(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    _catalog(monkeypatch, entry)
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(
            browser,
            lambda rows: entry["name"] in rows and rows[entry["name"]]["action"] == "register",
        )
        browser.find(kind=ui.table, marker="dataset-catalog").trigger(
            "register", rows[entry["name"]]
        )
        await browser.should_see(
            f"{entry['name']} registered. Only admins have access yet.", retries=200
        )
        await _catalog_rows(browser, lambda rows: rows[entry["name"]]["action"] == "registered")
        row = await _row_of(browser, entry["slug"])
    assert (row["version"], row["users"]) == (1, 0)


async def _register_by_hand(entry: CatalogEntry, admin: UUID, *, key: str = "") -> None:
    """Register ``entry``'s path name from the directory ``key``, its own by default."""
    async with get_admin_session() as session:
        await register_dataset(
            session,
            slug=entry["slug"],
            text=DatasetText(name="Older MONDO", description="Diseases.", agent_notes=""),
            measure={"key": key or entry["key"], "size_bytes": 1, "file_count": 1, "entries": []},
            admin_id=admin,
        )


@pytest.mark.asyncio
async def test_catalog_actions_of_an_admin_whose_rights_were_removed_are_refused(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch, test_engine: AsyncEngine
) -> None:
    absent = catalog_entry("Absent")
    present = catalog_entry("Present", state="present")
    launcher = _catalog(monkeypatch, absent, present)
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(browser, lambda rows: len(rows) == 2)
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Administrator).where(Administrator.user_id == admin[0]))
            await db.commit()
        table = browser.find(kind=ui.table, marker="dataset-catalog")
        table.trigger("download", rows["Absent"])
        table.trigger("register", rows["Present"])
        await browser.should_see(
            "Your admin session is no longer valid. Please refresh the page.", retries=200
        )
        await asyncio.sleep(0.3)
    assert launcher.downloads == []
    assert launcher.measures == []
    assert await _downloads_of(absent["key"]) == []


@pytest.mark.asyncio
async def test_a_launcher_that_cannot_answer_a_download_or_registration_is_reported(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = catalog_entry("Absent")
    present = catalog_entry("Present", state="present")
    launcher = _catalog(monkeypatch, absent, present)
    launcher.download_outage = LauncherUnavailableError("unavailable", "the launcher is gone")
    launcher.measure_outage = LauncherUnavailableError("unavailable", "the launcher is gone")
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(browser, lambda rows: len(rows) == 2)
        table = browser.find(kind=ui.table, marker="dataset-catalog")
        table.trigger("download", rows["Absent"])
        await browser.should_see(
            "Couldn't start the download of Absent (the launcher is gone)", retries=200
        )
        table.trigger("register", rows["Present"])
        await browser.should_see("Couldn't register Present (the launcher is gone)", retries=200)
    assert await _downloads_of(absent["key"]) == []
    assert await _live_dataset_count(present["slug"]) == 0


async def _live_dataset_count(slug: str) -> int:
    async with get_admin_session() as session:
        count: int | None = await session.scalar(
            select(func.count()).where(Dataset.slug == slug, Dataset.deleted_at.is_(None))
        )
    return count or 0


@pytest.mark.asyncio
async def test_register_says_when_the_entry_is_no_longer_downloaded(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    launcher = _catalog(monkeypatch, entry)
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(
            browser,
            lambda rows: entry["name"] in rows and rows[entry["name"]]["action"] == "register",
        )
        launcher.move(entry["key"], "absent")
        browser.find(kind=ui.table, marker="dataset-catalog").trigger(
            "register", rows[entry["name"]]
        )
        await browser.should_see(f"{entry['name']} is not downloaded", retries=200)
    assert await _live_dataset_count(entry["slug"]) == 0


@pytest.mark.asyncio
async def test_register_says_when_the_entry_was_registered_meanwhile(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    launcher = _catalog(monkeypatch, entry)
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(
            browser,
            lambda rows: entry["name"] in rows and rows[entry["name"]]["action"] == "register",
        )
        await _register_by_hand(entry, admin[0])
        browser.find(kind=ui.table, marker="dataset-catalog").trigger(
            "register", rows[entry["name"]]
        )
        await browser.should_see(f"{entry['name']} is already registered", retries=200)
    assert launcher.measures == [entry["key"]]
    assert await _live_dataset_count(entry["slug"]) == 1


@pytest.mark.asyncio
async def test_register_adds_a_version_to_the_live_dataset_with_the_entry_path_name(
    admin: tuple[UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = catalog_entry(state="present")
    _catalog(monkeypatch, entry)
    await _register_by_hand(entry, admin[0], key=f"{entry['slug']}-2025-06-01")
    async with _panel(admin) as browser:
        await _open_catalog(browser)
        rows = await _catalog_rows(
            browser,
            lambda rows: entry["name"] in rows and rows[entry["name"]]["action"] == "register",
        )
        browser.find(kind=ui.table, marker="dataset-catalog").trigger(
            "register", rows[entry["name"]]
        )
        await browser.should_see("Version 2 of Older MONDO added", retries=200)
        await _rows_once(
            browser,
            "datasets",
            lambda rows: any(
                row.get("slug") == entry["slug"] and row["version"] == 2 for row in rows
            ),
        )
