"""The share dialog is owner-gated: loading the share list requires the caller
to own the job, the dialog renders the list when the owner opens it, and the
job page builds the dialog only for the owner."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import core, ui
from nicegui.client import Client
from nicegui.page import page
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.auth import middleware as auth_middleware
from openscientist.auth.middleware import require_auth
from openscientist.database.models import Job, JobShare, Session, User
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.dialogs import (
    _load_job_shares,
    render_share_dialog,
)
from openscientist.webapp_components.components.paged_table import TablePage
from openscientist.webapp_components.pages.job_detail import _create_page_dialogs
from tests.db_outage import Forwarder
from tests.webapp.conftest import tick


@pytest.fixture(autouse=True)
def ui_slot() -> Generator[None, None, None]:
    """Create the pseudo script client, the way NiceGUI does for the first
    element outside a page request."""
    if core.script_client is None:
        core.script_mode = True
        core.script_client = Client(page("/")).__enter__()
    yield


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Carry the signed-in user id in NiceGUI storage, as a page does."""
    storage: dict[str, object] = {}
    monkeypatch.setattr(
        auth_middleware,
        "app",
        SimpleNamespace(storage=SimpleNamespace(user=storage)),
    )

    def sign_in(user_id: str) -> None:
        storage["user_id"] = user_id

    return sign_in


def _labels(element: ui.element) -> list[str]:
    return [
        child.text for child in element.descendants() if isinstance(child, ui.label) and child.text
    ]


def _share_rows(element: ui.element) -> list[tuple[str, str, str]]:
    """The name, email and permission of every share row the dialog's table holds."""
    return [
        (row["name"], row["email"], row["permission"])
        for child in element.descendants()
        if isinstance(child, ui.table)
        for row in child.rows
    ]


def _content_slot() -> ui.element:
    """The script client's content slot, guaranteed by the ui_slot fixture."""
    assert core.script_client is not None
    return core.script_client.content


@pytest_asyncio.fixture
async def seed_world(
    test_engine: AsyncEngine,
) -> AsyncGenerator[Callable[..., Awaitable[SimpleNamespace]], None]:
    """Seed an owner, a share holder and a caller with the given share level."""
    owner_ids: list[object] = []
    user_ids: list[object] = []

    async def seed(is_public: bool = False, caller_level: str | None = None) -> SimpleNamespace:
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            owner = User(email=f"owner-{uuid4().hex}@share.test", name="Share Owner")
            holder = User(email=f"holder-{uuid4().hex}@share.test", name="List Holder")
            caller = User(email=f"caller-{uuid4().hex}@share.test", name="Caller")
            session.add_all([owner, holder, caller])
            await session.flush()
            owner_ids.append(owner.id)
            user_ids.extend([owner.id, holder.id, caller.id])
            job = Job(
                owner_id=owner.id,
                research_question="Share dialog gating test",
                status="pending",
                is_public=is_public,
            )
            session.add(job)
            await session.flush()
            session.add(
                JobShare(job_id=job.id, shared_with_user_id=holder.id, permission_level="edit")
            )
            if caller_level is not None:
                session.add(
                    JobShare(
                        job_id=job.id,
                        shared_with_user_id=caller.id,
                        permission_level=caller_level,
                    )
                )
            await session.commit()
            return SimpleNamespace(owner=owner, holder=holder, caller=caller, job=job)

    yield seed

    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        for owner_id in owner_ids:
            job_ids = (
                (await session.execute(select(Job.id).where(Job.owner_id == owner_id)))
                .scalars()
                .all()
            )
            await session.execute(delete(JobShare).where(JobShare.job_id.in_(job_ids)))
            await session.execute(delete(Job).where(Job.owner_id == owner_id))
        await session.execute(delete(User).where(User.id.in_(user_ids)))
        await session.commit()


@pytest.mark.asyncio
async def test_the_owner_loads_the_share_list(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
) -> None:
    """The owner's load returns the recipient's name, email and level."""
    world = await seed_world()

    page = await _load_job_shares(str(world.job.id), str(world.owner.id), "", 0, 25)
    assert page.total == 1
    assert [(row["name"], row["email"], row["permission"]) for row in page.rows] == [
        (world.holder.name, world.holder.email, "edit")
    ]


@pytest.mark.asyncio
async def test_the_owner_pages_and_searches_the_share_list(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
) -> None:
    """A page holds only its slice of the shares ordered by email, and a search
    by name keeps only the matching recipient."""
    world = await seed_world(caller_level="view")
    job_id, owner_id = str(world.job.id), str(world.owner.id)

    second = await _load_job_shares(job_id, owner_id, "", 1, 1)
    searched = await _load_job_shares(job_id, owner_id, "list hold", 0, 25)

    assert second.total == 2
    assert [row["email"] for row in second.rows] == [world.holder.email]
    assert searched.total == 1
    assert [row["email"] for row in searched.rows] == [world.holder.email]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("share_level", "is_public"),
    [
        (None, False),  # signed-in stranger, private job
        (None, True),  # public-job reader
        ("view", True),  # view share recipient
        ("edit", True),  # edit share recipient
    ],
)
async def test_a_non_owner_loads_no_shares(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
    share_level: str | None,
    is_public: bool,
) -> None:
    """A stranger, public reader or share recipient gets no rows and no emails."""
    world = await seed_world(is_public=is_public, caller_level=share_level)

    page = await _load_job_shares(str(world.job.id), str(world.caller.id), "", 0, 25)
    assert page == TablePage([], 0)


@pytest.mark.asyncio
async def test_the_dialog_shows_the_share_list_when_the_owner_opens_it(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
    signed_in: Callable[[str], None],
) -> None:
    """Opening the dialog as the owner loads and renders the current share list
    before the dialog becomes visible."""
    world = await seed_world()
    signed_in(str(world.owner.id))

    with _content_slot():
        dialog = render_share_dialog(str(world.job.id))
        await dialog.open()

        rows = _share_rows(dialog.dialog)
    assert rows == [(world.holder.name, world.holder.email, "edit")]


@pytest.mark.asyncio
async def test_the_dialog_shows_no_shares_when_a_non_owner_opens_it(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
    signed_in: Callable[[str], None],
) -> None:
    """A non-owner's open renders no recipient names or emails."""
    world = await seed_world(is_public=True)
    signed_in(str(world.caller.id))

    with _content_slot():
        dialog = render_share_dialog(str(world.job.id))
        await dialog.open()

        labels = _labels(dialog.dialog)
        rows = _share_rows(dialog.dialog)
    assert rows == []
    assert "No shares yet" in labels


@pytest.mark.asyncio
async def test_a_reopened_dialog_forgets_the_typed_email_and_the_selected_user(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
    test_engine: AsyncEngine,
) -> None:
    world = await seed_world()
    async with AsyncSession(test_engine) as session:
        owner = await session.get_one(User, world.owner.id)
        owner.is_approved = True
        login, token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        session.add(login)
        await session.commit()

    async def job_page() -> None:
        dialog = render_share_dialog(str(world.job.id))
        ui.button("Open sharing", on_click=dialog.open)

    async with user_simulation(root=require_auth(job_page)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        opener = browser.find(kind=ui.button, content="Open sharing")
        [email] = browser.find(kind=ui.input, content="Email").elements
        dialog = next(e for e in email.ancestors() if isinstance(e, ui.dialog))

        async def open_dialog() -> None:
            opener.click()
            deadline = time.monotonic() + 5
            while not dialog.value:
                assert time.monotonic() < deadline, "the dialog never opened"
                await asyncio.sleep(0.02)

        async def reopen() -> None:
            browser.find(kind=ui.button, content="Close").click()
            assert not dialog.value
            await open_dialog()

        await open_dialog()
        email.set_value("nobody@share.test")
        await reopen()
        assert email.value == ""

        email.set_value(world.caller.email)
        browser.find(kind=ui.button, content="Add").click()
        await browser.should_see(kind=ui.label, content=world.caller.email, retries=50)
        assert not email.visible
        await reopen()
        assert (email.visible, email.value) == (True, "")
        await browser.should_not_see(kind=ui.label, content=world.caller.email)


async def _recipients(test_engine: AsyncEngine, *job_ids: UUID) -> set[UUID]:
    """The users the jobs ``job_ids`` are shared with."""
    async with AsyncSession(test_engine) as session:
        return set(
            await session.scalars(
                select(JobShare.shared_with_user_id).where(JobShare.job_id.in_(job_ids))
            )
        )


@pytest.mark.asyncio
async def test_the_owner_revokes_the_ticked_shares_of_this_job_only(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
    test_engine: AsyncEngine,
) -> None:
    """A share of another job and one revoked meanwhile are left out, a
    reopened dialog starts unticked, and losing the job refuses the rest."""
    world = await seed_world(caller_level="view")
    other = await seed_world()
    async with AsyncSession(test_engine) as session:
        foreign = await session.scalar(select(JobShare.id).where(JobShare.job_id == other.job.id))
        login, token = Session.issue(
            user_id=world.owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        session.add(login)
        await session.commit()
    foreign_row = {"id": str(foreign), "email": "foreign@share.test"}

    async def job_page() -> None:
        dialog = render_share_dialog(str(world.job.id))
        ui.button("Open sharing", on_click=dialog.open)

    async with user_simulation(root=require_auth(job_page)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Open sharing").click()
        await browser.should_see(kind=ui.table, marker="share-list", retries=50)
        [table] = browser.find(kind=ui.table, marker="share-list").elements
        deadline = time.monotonic() + 5
        while len(table.rows) != 2:
            assert time.monotonic() < deadline, f"never loaded: {table.rows}"
            await asyncio.sleep(0.02)
        rows = {row["name"]: row for row in table.rows}
        tick(browser, "share-list", rows["Caller"])
        browser.find(kind=ui.button, content="Close").click()
        browser.find(kind=ui.button, content="Open sharing").click()
        deadline = time.monotonic() + 5
        while table.selected:
            assert time.monotonic() < deadline, "the reopened dialog kept its tick"
            await asyncio.sleep(0.02)

        tick(browser, "share-list", foreign_row)
        browser.find(marker="revoke-shares").click()
        await browser.should_see("No ticked share is left to revoke", retries=50)
        assert await _recipients(test_engine, other.job.id) == {other.holder.id}

        tick(
            browser,
            "share-list",
            rows["Caller"],
            foreign_row,
            {"id": str(uuid4()), "email": "gone@share.test"},
            {"id": "no-id", "email": "forged@share.test"},
        )
        browser.find(marker="revoke-shares").click()
        await browser.should_see("Revoked 1 share", retries=50)
        while len(table.rows) != 1 or table.selected:
            assert time.monotonic() < deadline, f"never reloaded: {table.rows}"
            await asyncio.sleep(0.02)

        async with AsyncSession(test_engine) as session:
            job = await session.get_one(Job, world.job.id)
            job.owner_id = world.caller.id
            await session.commit()
        tick(browser, "share-list", rows["List Holder"])
        browser.find(marker="revoke-shares").click()
        await browser.should_see("Only the job owner can revoke shares", retries=50)
        async with AsyncSession(test_engine) as session:
            job = await session.get_one(Job, world.job.id)
            job.owner_id = world.owner.id
            await session.commit()

    assert await _recipients(test_engine, world.job.id, other.job.id) == {
        world.holder.id,
        other.holder.id,
    }


@pytest.mark.asyncio
async def test_shares_stay_when_the_database_fails_while_revoking(
    database: Forwarder,
    seed_world: Callable[..., Awaitable[SimpleNamespace]],
    test_engine: AsyncEngine,
) -> None:
    world = await seed_world(caller_level="view")
    before = await _recipients(test_engine, world.job.id)
    async with AsyncSession(test_engine) as session:
        login, token = Session.issue(
            user_id=world.owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        session.add(login)
        share = await session.scalar(select(JobShare.id).where(JobShare.job_id == world.job.id))
        await session.commit()

    async def job_page() -> None:
        dialog = render_share_dialog(str(world.job.id))
        ui.button("Open sharing", on_click=dialog.open)

    async with user_simulation(root=require_auth(job_page)) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        browser.find(kind=ui.button, content="Open sharing").click()
        await browser.should_see(kind=ui.table, marker="share-list", retries=50)
        tick(browser, "share-list", {"id": str(share)})
        database.down()
        browser.find(marker="revoke-shares").click()
        await browser.should_see("Error revoking shares", retries=100)
        database.up()
    assert await _recipients(test_engine, world.job.id) == before


@pytest.mark.asyncio
async def test_the_job_page_builds_no_owner_dialogs_for_a_non_owner(tmp_path: Path) -> None:
    """A non-owner's job page has no share or bin dialog, so forged events
    find no target."""
    with _content_slot():
        dialogs = _create_page_dialogs(
            job_id=str(uuid4()),
            job_manager=JobManager(jobs_dir=tmp_path),
            user_id=str(uuid4()),
            is_owner=False,
        )
    assert dialogs.share is None
    assert dialogs.open_delete is None


@pytest.mark.asyncio
async def test_the_job_page_builds_the_owner_dialogs_for_the_owner(tmp_path: Path) -> None:
    """The owner's job page keeps its share and bin dialogs."""
    with _content_slot():
        dialogs = _create_page_dialogs(
            job_id=str(uuid4()),
            job_manager=JobManager(jobs_dir=tmp_path),
            user_id=str(uuid4()),
            is_owner=True,
        )
    assert dialogs.share is not None
    assert dialogs.open_delete is not None
