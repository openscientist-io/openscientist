"""The admin adds sign-up domains with a button and removes them from their
chips, each change saved at once with its history row."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import app, ui
from nicegui.testing import User as SimulatedBrowser
from nicegui.testing import user_simulation
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import (
    Administrator,
    AdminSettingChange,
    AdminSettings,
    Session,
    User,
)
from openscientist.webapp_components.pages import settings_panel
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder


@pytest_asyncio.fixture
async def signed_in_admin(
    database: Forwarder, test_engine: AsyncEngine
) -> AsyncIterator[tuple[UUID, str]]:
    """A committed admin with a live session, and the default settings row."""
    await set_admin_settings_row(test_engine)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(email=f"admin-{uuid4().hex}@admin.test", name="Admin", is_approved=True)
        db.add(admin)
        await db.flush()
        login, token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([Administrator(user_id=admin.id), login])
        await db.commit()
    yield admin.id, token
    async with AsyncSession(test_engine) as db:
        await db.execute(
            delete(AdminSettingChange).where(AdminSettingChange.changed_by == admin.id)
        )
        await db.execute(delete(User).where(User.id == admin.id))
        await db.commit()
    await reset_admin_settings_row(test_engine)


def _settings_tab(admin: UUID) -> Callable[[], Awaitable[None]]:
    async def settings_tab() -> None:
        app.storage.user.update(user_id=str(admin), is_admin=True)
        await settings_panel.render_settings_panel()

    return settings_tab


async def _stored(test_engine: AsyncEngine) -> list[str]:
    async with AsyncSession(test_engine) as db:
        return list(await db.scalar(select(AdminSettings.auto_approve_email_domains)) or [])


async def _history(test_engine: AsyncEngine) -> list[tuple[str | None, str | None]]:
    async with AsyncSession(test_engine) as db:
        changes = await db.execute(
            select(AdminSettingChange.old_value, AdminSettingChange.new_value)
            .where(AdminSettingChange.setting == "Auto-approve email domains")
            .order_by(AdminSettingChange.changed_at)
        )
        return list(changes.tuples())


def _chips(browser: SimulatedBrowser) -> list[str]:
    """The domains the page shows, none rather than an error when the list is empty."""
    assert browser.client is not None
    return [
        element.text
        for element in browser.client.layout.descendants()
        if isinstance(element, ui.chip) and element.value
    ]


async def _chips_once(browser: SimulatedBrowser, expected: list[str]) -> None:
    """Wait for the chips to show exactly ``expected``, as a save runs in the background."""
    deadline = time.monotonic() + 5
    while _chips(browser) != expected:
        assert time.monotonic() < deadline, (
            f"the chips show {_chips(browser)}, notified {browser.notify.messages}"
        )
        await asyncio.sleep(0.02)


def _add(browser: SimulatedBrowser, text: str) -> None:
    browser.find(kind=ui.input, marker="domain-input").elements.pop().set_value(text)
    browser.find(marker="add-domain").click()


@pytest.mark.asyncio
async def test_an_admin_adds_and_removes_domains_each_saved_at_once(
    signed_in_admin: tuple[UUID, str], test_engine: AsyncEngine
) -> None:
    admin, token = signed_in_admin
    async with user_simulation(root=_settings_tab(admin)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        await browser.should_see("No domain is approved", retries=50)

        _add(browser, "Uni.Example")
        await _chips_once(browser, ["uni.example"])
        await browser.should_not_see("No domain is approved")
        assert browser.find(kind=ui.input, marker="domain-input").elements.pop().value == ""

        _add(browser, "lab.uni.example")
        await _chips_once(browser, ["lab.uni.example", "uni.example"])
        assert await _stored(test_engine) == ["lab.uni.example", "uni.example"]

        [uni] = [
            chip
            for chip in browser.find(kind=ui.chip, marker="approved-domain").elements
            if chip.text == "uni.example"
        ]
        uni.set_value(False)
        await browser.should_see("Removed uni.example", retries=50)
        await _chips_once(browser, ["lab.uni.example"])

    assert await _stored(test_engine) == ["lab.uni.example"]
    assert await _history(test_engine) == [
        ("none", "uni.example"),
        ("uni.example", "lab.uni.example, uni.example"),
        ("lab.uni.example, uni.example", "lab.uni.example"),
    ]


async def _store_elsewhere(test_engine: AsyncEngine, domains: list[str]) -> None:
    """Store ``domains`` the way another admin's tab would."""
    async with AsyncSession(test_engine) as db:
        await db.execute(update(AdminSettings).values(auto_approve_email_domains=domains))
        await db.commit()


@pytest.mark.asyncio
async def test_a_change_applies_to_the_list_another_admin_stored_meanwhile(
    signed_in_admin: tuple[UUID, str], test_engine: AsyncEngine
) -> None:
    admin, token = signed_in_admin
    async with user_simulation(root=_settings_tab(admin)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        await browser.should_see("No domain is approved", retries=50)

        await _store_elsewhere(test_engine, ["other.example"])
        _add(browser, "uni.example")
        await _chips_once(browser, ["other.example", "uni.example"])
        assert await _stored(test_engine) == ["other.example", "uni.example"]

        await _store_elsewhere(test_engine, ["uni.example"])
        [uni] = [
            chip
            for chip in browser.find(kind=ui.chip, marker="approved-domain").elements
            if chip.text == "uni.example"
        ]
        uni.set_value(False)
        await browser.should_see("No domain is approved", retries=50)

    assert await _stored(test_engine) == []


@pytest.mark.asyncio
async def test_a_removal_refused_after_losing_admin_rights_keeps_the_domain(
    signed_in_admin: tuple[UUID, str], test_engine: AsyncEngine
) -> None:
    admin, token = signed_in_admin
    async with user_simulation(root=_settings_tab(admin)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        await browser.should_see("No domain is approved", retries=50)
        _add(browser, "uni.example")
        await _chips_once(browser, ["uni.example"])

        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Administrator).where(Administrator.user_id == admin))
            await db.commit()
        browser.find(kind=ui.chip, marker="approved-domain").elements.pop().set_value(False)
        await browser.should_see(
            "Your admin session is no longer valid. Please refresh the page.", retries=50
        )
        await _chips_once(browser, ["uni.example"])

    assert await _stored(test_engine) == ["uni.example"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("uni.example", "uni.example is already approved."),
        ("not a domain", "'a' is not an email domain such as example.edu."),
        ("", "Type a domain such as example.edu first."),
    ],
)
async def test_a_domain_that_adds_nothing_is_refused_and_stores_nothing(
    signed_in_admin: tuple[UUID, str], test_engine: AsyncEngine, text: str, message: str
) -> None:
    admin, token = signed_in_admin
    await set_admin_settings_row(test_engine, auto_approve_email_domains=["uni.example"])
    async with user_simulation(root=_settings_tab(admin)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        await _chips_once(browser, ["uni.example"])

        _add(browser, text)
        await browser.should_see(message, retries=50)

    assert await _stored(test_engine) == ["uni.example"]
    assert await _history(test_engine) == []
