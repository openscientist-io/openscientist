"""The /skills page built in a real signed-in NiceGUI client, read at the
moment NiceGUI sends it (see ``served_page``)."""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ElementFilter, ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from sqlalchemy import delete, insert, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.auth.middleware import _store_authenticated_user, validate_session
from openscientist.database.models import Session, Skill, SkillSource, User
from openscientist.webapp_components.components.paged_table import NO_MATCH_MESSAGE, page_count
from openscientist.webapp_components.pages import skills_list
from openscientist.webapp_components.pages.skills_list import skills_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage
from tests.webapp.test_dialogs_prerendered import _fire_table_event
from tests.webapp.test_jobs_list_page import _until


@pytest_asyncio.fixture
async def skills_reader(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """An approved user's live session and one enabled skill in a category of its own."""
    category = f"flashtest-{uuid4().hex[:8]}"
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"reader-{uuid4().hex}@skills.test", name="Reader", is_approved=True)
        skill = Skill(
            name="Survival analysis",
            slug=f"survival-{uuid4().hex[:8]}",
            category=category,
            description="Kaplan-Meier and Cox models",
            content="# Survival",
            content_hash=uuid4().hex,
        )
        db.add_all([user, skill])
        await db.flush()
        login, login_token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield {
        "token": login_token,
        "skill_id": str(skill.id),
        "category": category,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Skill).where(Skill.id == skill.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


def _tables(client: Client) -> list[ui.table]:
    return [e for e in client.elements.values() if isinstance(e, ui.table) and not e.is_deleted]


def _sent(client: Client) -> dict[str, Any]:
    select = next(e for e in client.elements.values() if isinstance(e, ui.select))
    return {
        "skill_ids": {row["id"] for table in _tables(client) for row in table.rows},
        "categories": list(select.options),
    }


def _labels(client: Client) -> list[str]:
    with client:
        return [label.text for label in ElementFilter(kind=ui.label)]


def _search_box(client: Client) -> ui.input:
    return next(e for e in client.elements.values() if isinstance(e, ui.input))


@pytest.mark.asyncio
async def test_the_first_html_already_holds_the_skills_and_categories(
    database: Forwarder, skills_reader: dict[str, str], served_page: ServedPage
) -> None:
    client, sent = await served_page(skills_reader["token"], skills_page, _sent)
    assert skills_reader["skill_id"] in sent["skill_ids"]
    assert skills_reader["category"] in sent["categories"]
    assert _search_box(client).visible


@pytest.mark.asyncio
async def test_no_enabled_skills_means_no_search_box(
    database: Forwarder,
    skills_reader: dict[str, str],
    served_page: ServedPage,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Earlier tests can leave enabled skills in the session-wide database.
    # Give the page an empty catalog inside this test's rollback transaction.
    await db_session.execute(update(Skill).values(is_enabled=False))

    @asynccontextmanager
    async def catalog_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    monkeypatch.setattr(skills_list, "get_session_ctx", catalog_session)
    client, sent = await served_page(skills_reader["token"], skills_page, _sent)
    assert sent["skill_ids"] == set()
    assert "No skills available yet." in _labels(client)
    assert not _search_box(client).visible


@pytest.mark.asyncio
async def test_a_search_matching_no_skill_keeps_the_box_and_offers_to_clear_it(
    database: Forwarder, skills_reader: dict[str, str]
) -> None:
    async with user_simulation(root=skills_page) as browser:
        browser.http_client.cookies.set("session_token", skills_reader["token"])
        await browser.open("/")
        await browser.should_see(kind=ui.table, retries=50)
        assert browser.client is not None
        search = _search_box(browser.client)
        search.set_value("zzqxnomatch")
        await browser.should_see(NO_MATCH_MESSAGE, retries=50)
        assert search.visible


@pytest.mark.asyncio
async def test_a_failed_load_says_so_instead_of_an_empty_table(
    database: Forwarder, skills_reader: dict[str, str], served_page: ServedPage
) -> None:
    """The database goes away once the visitor is signed in, while the skills load."""

    async def build_without_database() -> None:
        user_info = await validate_session(skills_reader["token"])
        assert user_info is not None
        _store_authenticated_user(user_info)
        database.down()
        await inspect.unwrap(skills_page)()

    client, sent = await served_page(skills_reader["token"], build_without_database, _sent)
    assert sent["skill_ids"] == set()
    assert "Couldn't load the skills. Try again in a moment." in _labels(client)
    assert _tables(client) == []


@pytest_asyncio.fixture
async def many_skills(
    skills_reader: dict[str, str], test_engine: AsyncEngine
) -> AsyncIterator[list[str]]:
    """The names of 130 enabled skills in a category that sorts after every other."""
    category = f"zzzz-{uuid4().hex[:8]}"
    names = [f"Skill {index:03d}" for index in range(130)]
    async with AsyncSession(test_engine) as db:
        await db.execute(
            insert(Skill),
            [
                {
                    "name": name,
                    "slug": f"{category}-{index}",
                    "category": category,
                    "description": name,
                    "content": "# " + name,
                    "content_hash": uuid4().hex,
                }
                for index, name in enumerate(names)
            ],
        )
        await db.commit()
    yield names
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Skill).where(Skill.category == category))
        await db.commit()


@pytest.mark.asyncio
async def test_the_last_page_reaches_skills_past_the_first_hundred(
    database: Forwarder,
    skills_reader: dict[str, str],
    many_skills: list[str],
    served_page: ServedPage,
) -> None:
    client, _ = await served_page(skills_reader["token"], skills_page, lambda c: None)
    (table,) = _tables(client)
    total = table.pagination["rowsNumber"]
    assert total >= len(many_skills) + 1
    assert len(table.rows) == table.pagination["rowsPerPage"]

    last = page_count(total, table.pagination["rowsPerPage"])
    await _fire_table_event(table, "request", {"pagination": {"page": last}}, client)

    assert table.rows[-1]["name"] == many_skills[-1]
    assert "content" not in table.rows[-1]


@pytest.mark.asyncio
async def test_a_category_lists_only_its_skills_with_their_source(
    database: Forwarder,
    skills_reader: dict[str, str],
    served_page: ServedPage,
    test_engine: AsyncEngine,
) -> None:
    category = f"synced-{uuid4().hex[:8]}"
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        source = SkillSource(
            source_type="github", name="Lab skills", last_synced_at=datetime.now(UTC)
        )
        db.add(source)
        await db.flush()
        synced = Skill(
            name="Synced skill",
            slug=f"synced-{uuid4().hex[:8]}",
            category=category,
            content="# Synced",
            content_hash=uuid4().hex,
            source_id=source.id,
        )
        db.add(synced)
        await db.commit()
    try:
        client, _ = await served_page(skills_reader["token"], skills_page, lambda c: None)
        (table,) = _tables(client)
        select = next(e for e in client.elements.values() if isinstance(e, ui.select))

        with client:
            select.value = category
        await _until(lambda: [row["id"] for row in table.rows] == [str(synced.id)])
        assert table.rows[0]["source"] == "Lab skills (github)"
        assert table.rows[0]["last_synced"] != "-"

        with client:
            select.value = skills_reader["category"]
        await _until(lambda: [row["id"] for row in table.rows] == [skills_reader["skill_id"]])
        assert table.rows[0]["source"] == "Built-in"
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Skill).where(Skill.id == synced.id))
            await db.execute(delete(SkillSource).where(SkillSource.id == source.id))
            await db.commit()
