"""Every page has one main heading, which screen readers use to tell what it is."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from nicegui.testing import user_simulation
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.auth.middleware import _show_database_unavailable
from openscientist.database.models import (
    Administrator,
    Dataset,
    DatasetVersion,
    Job,
    JobChatMessage,
    Session,
    Skill,
    User,
)
from openscientist.job_manager import JobManager
from openscientist.settings import clear_settings_cache
from openscientist.webapp_components.pages.admin import admin_page
from openscientist.webapp_components.pages.api_keys import api_keys_page
from openscientist.webapp_components.pages.datasets_list import dataset_detail_page, datasets_page
from openscientist.webapp_components.pages.docs import docs_page
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.login import login_page
from openscientist.webapp_components.pages.mock_login import mock_login_form
from openscientist.webapp_components.pages.new_job import new_job_page
from openscientist.webapp_components.pages.skill_detail import skill_detail_page
from openscientist.webapp_components.pages.skills_list import skills_page
from openscientist.webapp_components.pages.user_settings import user_settings_page
from tests.db_outage import Forwarder


@dataclass(frozen=True)
class _Site:
    token: str
    slug: str
    job_id: str


@pytest_asyncio.fixture
async def site(
    database: Forwarder, test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[_Site]:
    """An administrator's session, with a skill, a dataset and a job, whose skill
    text and chat reply start with a first-level heading of their own."""
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    slug = f"headings-{uuid4().hex[:8]}"
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(email=f"{slug}@headings.test", name="Admin", is_approved=True)
        db.add(admin)
        await db.flush()
        login, token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        skill = Skill(
            name="Survival analysis",
            slug=slug,
            category=slug,
            description="Cox models",
            content="# Protocol\n\n## Steps",
            content_hash=uuid4().hex,
        )
        dataset = Dataset(
            slug=slug, name="Mouse liver atlas", description="Hepatocytes", created_by=admin.id
        )
        job = Job(
            owner_id=admin.id,
            research_question="Which lipids accumulate?",
            short_title="Retina lipids",
            status="completed",
        )
        db.add_all([Administrator(user_id=admin.id), login, skill, dataset, job])
        await db.flush()
        db.add_all(
            [
                DatasetVersion(
                    dataset_id=dataset.id,
                    number=1,
                    source_key=slug,
                    size_bytes=1,
                    file_count=1,
                    entries=[],
                    registered_by=admin.id,
                ),
                JobChatMessage(job_id=job.id, role="assistant", content="# Strongest finding"),
            ]
        )
        await db.commit()
    yield _Site(token, slug, str(job.id))
    async with AsyncSession(test_engine) as db:
        for row in (job, dataset, skill, admin):
            await db.execute(delete(type(row)).where(type(row).id == row.id))
        await db.commit()


def _main_headings(client: Client) -> list[str]:
    """The text of every ``h1`` the browser gets, those inside markdown included."""
    headings = []
    for element in client.elements.values():
        if element.tag == "h1":
            assert isinstance(element, ui.label)
            headings.append(element.text)
        elif isinstance(element, ui.markdown):
            headings += re.findall(r"<h1[^>]*>(.*?)</h1>", element.props["innerHTML"])
    return headings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "heading"),
    [
        (lambda _: jobs_page(), "Jobs"),
        (lambda _: new_job_page(), "Submit discovery job"),
        (lambda _: skills_page(), "Skills"),
        (lambda _: datasets_page(), "Datasets"),
        (lambda _: api_keys_page(), "API keys"),
        (lambda _: user_settings_page(), "Settings"),
        (lambda _: docs_page(), "OpenScientist documentation"),
        (lambda _: admin_page(), "Admin"),
        (lambda site: skill_detail_page(site.slug, site.slug), "Survival analysis"),
        (lambda site: skill_detail_page(site.slug, "missing"), "Skill not found"),
        (lambda site: dataset_detail_page(site.slug), "Mouse liver atlas"),
        (lambda _: dataset_detail_page("missing"), "Dataset not found"),
        (lambda site: job_detail_page(site.job_id), "Retina lipids"),
        (lambda _: job_detail_page("missing"), "Job not found"),
    ],
)
async def test_a_signed_in_page_has_one_main_heading(
    page: Callable[[_Site], Awaitable[None]], heading: str, site: _Site
) -> None:
    async def root() -> None:
        await page(site)

    async with user_simulation(root=root) as browser:
        browser.http_client.cookies.set("session_token", site.token)
        await browser.open("/")
        assert browser.client is not None
        assert _main_headings(browser.client) == [heading]


@pytest.mark.asyncio
async def test_the_login_page_has_one_main_heading() -> None:
    async with user_simulation(root=login_page) as browser:
        await browser.open("/")
        assert browser.client is not None
        assert _main_headings(browser.client) == ["Login"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dev_mode", "heading"),
    [("true", "🧪 Mock OAuth Login"), ("false", "Mock authentication is not enabled")],
)
async def test_the_mock_login_page_has_one_main_heading(
    dev_mode: str,
    heading: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENSCIENTIST_DEV_MODE", dev_mode)
    clear_settings_cache()
    try:
        async with user_simulation(root=mock_login_form) as browser:
            await browser.open("/")
            assert browser.client is not None
            assert _main_headings(browser.client) == [heading]
    finally:
        clear_settings_cache()


@pytest.mark.asyncio
async def test_the_database_outage_page_has_one_main_heading() -> None:
    async with user_simulation(root=_show_database_unavailable) as browser:
        await browser.open("/")
        assert browser.client is not None
        assert _main_headings(browser.client) == [
            "OpenScientist cannot reach its database right now."
        ]
