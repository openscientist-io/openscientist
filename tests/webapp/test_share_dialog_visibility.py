"""Only a change made by the user saves the visibility and shows a toast."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from nicegui import ui
from nicegui.testing import User as Browser
from nicegui.testing import user_simulation
from sqlalchemy import select

from openscientist.auth.middleware import require_auth
from openscientist.database.models import DatasetVersion, Job, JobDataset, Session
from openscientist.database.session import get_admin_session
from openscientist.webapp_components.components import dialogs
from tests import test_datasets
from tests.test_datasets import _People
from tests.test_datasets_picked import _atlas_held_by_alice
from tests.test_share_datasets import job_with_dataset

people = test_datasets.people

PUBLIC = "Any signed-in user with the link can now view this job"
PRIVATE = "This job is private again"

Save = Callable[[str, bool, str], Awaitable[tuple[bool, str]]]


async def _alices_job(
    people: _People, *, is_public: bool = False, access: str = "all_granted"
) -> tuple[UUID, str]:
    """A job of Alice's and a session token of hers."""
    job_id = await job_with_dataset(people, access, None)
    async with get_admin_session() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        job.is_public = is_public
        login, token = Session.issue(
            user_id=people.alice, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        session.add(login)
        await session.commit()
    return job_id, token


async def _is_public(job_id: UUID) -> bool:
    async with get_admin_session() as session:
        job = await session.get(Job, job_id)
    assert job is not None
    return job.is_public


def _share_page(job_id: UUID) -> Callable[..., object]:
    async def page() -> None:
        dialog = dialogs.render_share_dialog(str(job_id))
        ui.button("Open share dialog", on_click=dialog.open)

    return require_auth(page)


async def _open_dialog(browser: Browser, token: str) -> ui.switch:
    browser.http_client.cookies.set("session_token", token)
    await browser.open("/")
    browser.find("Open share dialog").click()
    await browser.should_see("Share Job", retries=50)
    (dialog,) = browser.find(kind=ui.dialog).elements
    for _ in range(100):
        if dialog.value:
            break
        await asyncio.sleep(0.05)
    assert dialog.value
    (switch,) = browser.find(kind=ui.switch).elements
    return switch


async def _settle(browser: Browser, toasts: int) -> list[str]:
    """The toasts once ``toasts`` have shown and any further save had time to run."""
    for _ in range(100):
        if len(browser.notify.messages) >= toasts:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)
    return browser.notify.messages


def _record_saves(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    saves: list[bool] = []
    real_save: Save = dialogs._set_job_public_from_ui

    async def recorded(job_id: str, is_public: bool, user_id: str) -> tuple[bool, str]:
        saves.append(is_public)
        return await real_save(job_id, is_public, user_id)

    monkeypatch.setattr(dialogs, "_set_job_public_from_ui", recorded)
    return saves


@pytest.mark.asyncio
async def test_opening_the_dialog_on_a_public_job_saves_nothing(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, token = await _alices_job(people, is_public=True)
    saves = _record_saves(monkeypatch)

    async with user_simulation(root=_share_page(job_id)) as browser:
        switch = await _open_dialog(browser, token)
        assert await _settle(browser, 0) == []
        assert switch.value is True
    assert saves == []


@pytest.mark.asyncio
async def test_each_change_by_the_user_saves_and_notifies_once(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, token = await _alices_job(people)
    saves = _record_saves(monkeypatch)

    async with user_simulation(root=_share_page(job_id)) as browser:
        await _open_dialog(browser, token)
        browser.find(kind=ui.switch).click()
        assert await _settle(browser, 1) == [PUBLIC]
        assert await _is_public(job_id)
        browser.find(kind=ui.switch).click()
        assert await _settle(browser, 2) == [PUBLIC, PRIVATE]
        assert not await _is_public(job_id)
    assert saves == [True, False]


@pytest.mark.asyncio
async def test_a_refused_change_returns_the_switch_without_saving_again(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job gets its first picked dataset while the dialog is open."""
    dataset = await _atlas_held_by_alice(people)
    job_id, token = await _alices_job(people, access="picked")
    saves = _record_saves(monkeypatch)

    async with user_simulation(root=_share_page(job_id)) as browser:
        switch = await _open_dialog(browser, token)
        async with get_admin_session() as session:
            version = await session.scalar(
                select(DatasetVersion.id).where(DatasetVersion.dataset_id == dataset)
            )
            assert version is not None
            session.add(JobDataset(job_id=job_id, dataset_version_id=version))
            await session.commit()
        browser.find(kind=ui.switch).click()
        (message,) = await _settle(browser, 1)
        assert "cannot be made public" in message
        assert switch.value is False
    assert saves == [True]


@pytest.mark.asyncio
async def test_a_failed_change_returns_the_switch_without_saving_again(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, token = await _alices_job(people)
    saves: list[bool] = []

    async def failing_save(job_id: str, is_public: bool, user_id: str) -> tuple[bool, str]:
        saves.append(is_public)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(dialogs, "_set_job_public_from_ui", failing_save)

    async with user_simulation(root=_share_page(job_id)) as browser:
        switch = await _open_dialog(browser, token)
        browser.find(kind=ui.switch).click()
        assert await _settle(browser, 1) == ["Error changing visibility"]
        assert switch.value is False
    assert saves == [True]


@pytest.mark.asyncio
async def test_quick_double_switching_ends_on_the_last_choice(
    people: _People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first save is slow, so the second choice is made while it runs."""
    job_id, token = await _alices_job(people)
    first_save_started, release_first_save = asyncio.Event(), asyncio.Event()
    real_save: Save = dialogs._set_job_public_from_ui

    async def slow_first_save(job_id: str, is_public: bool, user_id: str) -> tuple[bool, str]:
        if is_public:
            first_save_started.set()
            await release_first_save.wait()
        return await real_save(job_id, is_public, user_id)

    monkeypatch.setattr(dialogs, "_set_job_public_from_ui", slow_first_save)

    async with user_simulation(root=_share_page(job_id)) as browser:
        switch = await _open_dialog(browser, token)
        shown: list[bool] = []
        switch.on_value_change(lambda event: shown.append(event.value))
        browser.find(kind=ui.switch).click()
        await asyncio.wait_for(first_save_started.wait(), 5)
        browser.find(kind=ui.switch).click()
        await asyncio.sleep(0.5)
        release_first_save.set()
        assert await _settle(browser, 2) == [PUBLIC, PRIVATE]
        assert shown == [True, False]
        assert switch.value is False
    assert not await _is_public(job_id)
