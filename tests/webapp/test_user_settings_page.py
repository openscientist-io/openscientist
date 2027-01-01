"""The settings page deletes the signed-in user's account once they type their email."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.testing import user_simulation
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.auth.account import ADMINISTRATOR_REFUSAL
from openscientist.database.models import Administrator, Job, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.user_settings import user_settings_page
from tests.db_outage import Forwarder


@dataclass
class _Account:
    user_id: UUID
    email: str
    token: str
    job_id: UUID


@pytest_asyncio.fixture
async def account(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Account]:
    """A signed-in user who owns one ended job."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"leaving-{uuid4().hex}@settings.test", name="Leaving")
        db.add(user)
        await db.flush()
        login, token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        job = Job(owner_id=user.id, research_question="Ended?", status="completed")
        db.add_all([login, job])
        await db.commit()
    yield _Account(user.id, user.email, token, job.id)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


async def _user_exists(engine: AsyncEngine, user_id: UUID) -> bool:
    async with AsyncSession(engine) as db:
        return await db.get(User, user_id) is not None


@pytest.mark.asyncio
async def test_typing_the_email_and_confirming_deletes_the_account(
    account: _Account, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    with patch("openscientist.web_app.get_job_manager", return_value=manager):
        async with user_simulation(root=user_settings_page) as browser:
            browser.http_client.cookies.set("session_token", account.token)
            await browser.open("/")
            browser.find("Delete my account").click()
            await browser.should_see("Delete account permanently")
            (confirm,) = browser.find("Delete account permanently").elements
            assert isinstance(confirm, ui.button)
            assert not confirm.enabled
            browser.find(ui.input).type(f" {account.email.upper()} ")
            browser.find("Delete account permanently").click()
            deadline = time.monotonic() + 10
            while await _user_exists(test_engine, account.user_id):
                assert time.monotonic() < deadline, "the account was not deleted"
                await asyncio.sleep(0.05)
    async with AsyncSession(test_engine) as db:
        assert await db.get(Job, account.job_id) is None


@pytest.mark.asyncio
async def test_an_administrator_is_told_why_the_account_cannot_be_deleted(
    account: _Account, test_engine: AsyncEngine
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(Administrator(user_id=account.user_id))
        await db.commit()
    async with user_simulation(root=user_settings_page) as browser:
        browser.http_client.cookies.set("session_token", account.token)
        await browser.open("/")
        await browser.should_see(ADMINISTRATOR_REFUSAL)
        await browser.should_not_see("Delete my account")


async def _revoke_session(engine: AsyncEngine, account: _Account) -> None:
    async with AsyncSession(engine) as db:
        await db.execute(delete(Session).where(Session.user_id == account.user_id))
        await db.commit()


async def _grant_admin(engine: AsyncEngine, account: _Account) -> None:
    async with AsyncSession(engine) as db:
        db.add(Administrator(user_id=account.user_id))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_revoke_session, "Your session is no longer valid. Please sign in again."),
        (_grant_admin, ADMINISTRATOR_REFUSAL),
    ],
    ids=["session-revoked", "made-admin"],
)
async def test_a_confirmation_after_the_account_changed_deletes_nothing(
    account: _Account,
    test_engine: AsyncEngine,
    tmp_path: Path,
    change: Callable[[AsyncEngine, _Account], Awaitable[None]],
    message: str,
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    with patch("openscientist.web_app.get_job_manager", return_value=manager):
        async with user_simulation(root=user_settings_page) as browser:
            browser.http_client.cookies.set("session_token", account.token)
            await browser.open("/")
            browser.find("Delete my account").click()
            await browser.should_see("Delete account permanently")
            browser.find(ui.input).type(account.email)
            await change(test_engine, account)
            browser.find("Delete account permanently").click()
            await browser.should_see(message, retries=50)
    assert await _user_exists(test_engine, account.user_id)
    async with AsyncSession(test_engine) as db:
        assert await db.get(Job, account.job_id) is not None


@pytest.mark.asyncio
async def test_a_failed_deletion_is_reported_and_logged(
    account: _Account,
    test_engine: AsyncEngine,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    with (
        patch("openscientist.web_app.get_job_manager", return_value=manager),
        patch.object(manager, "delete_job", side_effect=RuntimeError("disk gone")),
    ):
        async with user_simulation(root=user_settings_page) as browser:
            browser.http_client.cookies.set("session_token", account.token)
            await browser.open("/")
            browser.find("Delete my account").click()
            await browser.should_see("Delete account permanently")
            browser.find(ui.input).type(account.email)
            browser.find("Delete account permanently").click()
            await browser.should_see("Failed to delete your account. Please try again.", retries=50)
    assert await _user_exists(test_engine, account.user_id)
    assert "disk gone" in caplog.text
