"""The Datasets tab and a dataset's page, as a user with access, a user without
and an admin see them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Administrator, Dataset, Session, User
from openscientist.database.session import get_admin_session
from openscientist.datasets import DatasetText, add_version, grant_dataset, register_dataset
from openscientist.webapp_components.pages.datasets_list import (
    dataset_detail_page,
    datasets_page,
)
from openscientist.webapp_components.pages.new_job import _render_datasets_line
from tests.db_outage import Forwarder
from tests.webapp.test_admin_datasets_panel import _rows_once


@dataclass(frozen=True)
class _Visitors:
    admin: str
    reader: str
    stranger: str
    slug: str
    first_key: str
    reader_id: UUID
    stranger_id: UUID


async def _signed_in(db: AsyncSession, name: str) -> tuple[User, str]:
    user = User(email=f"{name}-{uuid4().hex}@datasets.test", name=name, is_approved=True)
    db.add(user)
    await db.flush()
    login, token = Session.issue(user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1))
    db.add(login)
    return user, token


@pytest_asyncio.fixture
async def visitors(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Visitors]:
    """The session tokens of an admin, a user with access to a two-version
    dataset and a user without, and the dataset's path name and first directory."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin, admin_token = await _signed_in(db, "Admin")
        reader, reader_token = await _signed_in(db, "Reader")
        stranger, stranger_token = await _signed_in(db, "Stranger")
        db.add(Administrator(user_id=admin.id))
        await db.commit()
    slug, first_key = f"atlas-{uuid4().hex[:8]}", f"Atlas_{uuid4().hex[:8]}"
    async with get_admin_session() as session:
        dataset = await register_dataset(
            session,
            slug=slug,
            text=DatasetText(
                name="Mouse liver atlas",
                description="Single-cell RNA-seq of mouse hepatocytes.",
                agent_notes="Load with scanpy.",
            ),
            measure={"key": first_key, "size_bytes": 2000, "file_count": 2, "entries": []},
            admin_id=admin.id,
        )
    async with get_admin_session() as session:
        await add_version(
            session,
            dataset.id,
            {
                "key": f"{first_key}_v2",
                "size_bytes": 4_200_000,
                "file_count": 7,
                "entries": ["cells.h5ad"],
            },
            admin.id,
        )
    async with get_admin_session() as session:
        await grant_dataset(session, dataset.id, reader.id, admin.id)
    yield _Visitors(
        admin_token, reader_token, stranger_token, slug, first_key, reader.id, stranger.id
    )
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Dataset).where(Dataset.created_by == admin.id))
        await db.execute(delete(User).where(User.id.in_([admin.id, reader.id, stranger.id])))
        await db.commit()


def _versions(slug: str) -> partial[object]:
    return partial(dataset_detail_page, slug)


@pytest.mark.asyncio
async def test_the_datasets_tab_lists_the_granted_datasets_only(visitors: _Visitors) -> None:
    for token, listed in ((visitors.reader, True), (visitors.stranger, False)):
        async with user_simulation(root=datasets_page) as browser:
            browser.http_client.cookies.set("session_token", token)
            await browser.open("/")
            if listed:
                [row] = await _rows_once(browser, "datasets", lambda rows: len(rows) == 1)
                assert (row["slug"], row["version"], row["size"], row["mount"]) == (
                    visitors.slug,
                    2,
                    "4.0 MB",
                    f"/datasets/{visitors.slug}",
                )
            else:
                await browser.should_see("No datasets yet", retries=50)


@pytest.mark.asyncio
async def test_new_job_counts_the_datasets_the_job_gets_and_lists_them(
    visitors: _Visitors,
) -> None:
    async with user_simulation(root=partial(_render_datasets_line, visitors.reader_id)) as browser:
        await browser.open("/")
        await browser.should_see("This job gets 1 dataset read-only under /datasets.", retries=50)
        browser.find(kind=ui.button, content="View").click()
        await browser.should_see("Datasets of the Job")
        [row] = await _rows_once(browser, "datasets", lambda rows: len(rows) == 1)
        assert (row["slug"], row["version"]) == (visitors.slug, 2)

    async with user_simulation(
        root=partial(_render_datasets_line, visitors.stranger_id)
    ) as browser:
        await browser.open("/")
        await browser.should_not_see("This job gets", retries=20)
        await browser.should_not_see(kind=ui.button, content="View")


@pytest.mark.asyncio
async def test_a_user_with_access_sees_the_versions_and_the_agents_skill(
    visitors: _Visitors,
) -> None:
    async with user_simulation(root=_versions(visitors.slug)) as browser:
        browser.http_client.cookies.set("session_token", visitors.reader)
        await browser.open("/")
        await browser.should_see("Single-cell RNA-seq of mouse hepatocytes.", retries=50)
        await browser.should_see("Version 2, ")
        await browser.should_see("4.0 MB, 7 files")
        rows = await _rows_once(browser, "dataset-versions", lambda rows: len(rows) == 2)
        assert [(row["number"], row["files"], row["directory"]) for row in rows] == [
            (2, 7, ""),
            (1, 2, ""),
        ]
        table = browser.find(kind=ui.table, marker="dataset-versions").elements.pop()
        assert "directory" not in {column["name"] for column in table.columns}
        skill = browser.find(kind=ui.code).elements.pop().content
        assert f"- `/datasets/{visitors.slug}/cells.h5ad`" in skill
        assert "Load with scanpy." in skill


@pytest.mark.asyncio
async def test_an_admin_sees_each_versions_directory_in_the_source(visitors: _Visitors) -> None:
    async with user_simulation(root=_versions(visitors.slug)) as browser:
        browser.http_client.cookies.set("session_token", visitors.admin)
        await browser.open("/")
        rows = await _rows_once(browser, "dataset-versions", lambda rows: len(rows) == 2)
        assert [row["directory"] for row in rows] == [
            f"{visitors.first_key}_v2",
            visitors.first_key,
        ]
        table = browser.find(kind=ui.table, marker="dataset-versions").elements.pop()
        assert "directory" in {column["name"] for column in table.columns}


@pytest.mark.asyncio
async def test_a_user_without_access_learns_nothing_about_the_dataset(
    visitors: _Visitors,
) -> None:
    async with user_simulation(root=_versions(visitors.slug)) as browser:
        browser.http_client.cookies.set("session_token", visitors.stranger)
        await browser.open("/")
        await browser.should_see("Dataset not found", retries=50)
        await browser.should_not_see("Mouse liver atlas")


@pytest.mark.asyncio
async def test_a_failed_load_says_so(visitors: _Visitors, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(user_id: UUID, slug: str) -> None:
        raise ConnectionError("database gone")

    monkeypatch.setattr("openscientist.webapp_components.pages.datasets_list.dataset_view", failing)
    async with user_simulation(root=_versions(visitors.slug)) as browser:
        browser.http_client.cookies.set("session_token", visitors.reader)
        await browser.open("/")
        await browser.should_see("Failed to load dataset", retries=50)
        await browser.should_not_see("Mouse liver atlas")
