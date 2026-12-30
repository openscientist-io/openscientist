"""The /admin page built in a real signed-in NiceGUI client, read at the
moment NiceGUI sends it (see ``served_page``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import ClassVar, Self
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import app, ui
from nicegui.client import Client
from nicegui.element_filter import ElementFilter
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.auth.middleware import require_auth
from openscientist.database.models import (
    Administrator,
    CostRecord,
    Job,
    ReviewToken,
    Session,
    User,
)
from openscientist.database.models.session import hash_session_token
from openscientist.job_container.launcher_client import ContainerEntry, StatsResponse
from openscientist.webapp_components.pages.admin import (
    admin_page,
    render_containers_panel,
    render_review_tokens_panel,
)
from openscientist.webapp_components.utils import container_dashboard
from openscientist.webapp_components.utils.container_dashboard import (
    ContainerInfo,
    DashboardData,
    JobContainerGroup,
)
from openscientist.webapp_components.utils.permissions import AdminAccess
from tests.db_outage import Forwarder
from tests.webapp.conftest import (
    OpenPage,
    ServedPage,
    WireMessage,
    drain_outbox,
    fire_click_twice,
    fire_clicks,
)


@pytest_asyncio.fixture
async def admin_with_a_pending_user(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """An admin's live session and an unapproved user, committed."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(email=f"admin-{uuid4().hex}@admin.test", name="Admin", is_approved=True)
        pending = User(email=f"pending-{uuid4().hex}@admin.test", name="Pending", is_approved=False)
        db.add_all([admin, pending])
        await db.flush()
        db.add(Administrator(user_id=admin.id))
        login, login_token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield {"token": login_token, "pending_id": str(pending.id), "admin_id": str(admin.id)}
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id.in_([admin.id, pending.id])))
        await db.commit()


@pytest_asyncio.fixture
async def signed_in_admin(test_engine: AsyncEngine) -> AsyncIterator[tuple[User, str]]:
    """An admin's live session, committed."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(
            email=f"double-token-{uuid4().hex}@admin.test",
            name="Token Admin",
            is_approved=True,
        )
        db.add(admin)
        await db.flush()
        db.add(Administrator(user_id=admin.id))
        login, login_token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield admin, login_token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(User).where(User.id == admin.id))
        await db.commit()


def _user_row_ids(client: Client) -> set[str]:
    tables = [e for e in client.elements.values() if isinstance(e, ui.table)]
    return {str(row["id"]) for table in tables for row in table.rows}


@pytest.mark.asyncio
async def test_the_first_html_already_holds_the_users_table(
    database: Forwarder, admin_with_a_pending_user: dict[str, str], served_page: ServedPage
) -> None:
    """The Users tab, shown first, is filled before NiceGUI sends the page."""
    _, sent = await served_page(admin_with_a_pending_user["token"], admin_page, _user_row_ids)
    assert admin_with_a_pending_user["pending_id"] in sent


def _agent_container() -> ContainerInfo:
    return ContainerInfo(
        container_id="abc123",
        name="openscientist-agent-job-1",
        container_type="agent",
        job_id="job-1",
        status="exited",
        created_at=None,
    )


def _spend_payload(spend_usd: float = 1.23) -> DashboardData:
    """A launcher payload whose one job group carries a spend."""
    return DashboardData(
        docker_available=True,
        job_groups=[
            JobContainerGroup(
                job_id="job-1",
                title="First question",
                status="completed",
                owner_email="owner@example.com",
                current_iteration=1,
                max_iterations=5,
                spend_usd=spend_usd,
                agent_container=_agent_container(),
            )
        ],
    )


def _spend_badges(client: Client) -> set[str]:
    """The dollar figures the Containers tab's job rows show, for a spend check."""
    with client:
        return {
            str(row["spend"])
            for table in ElementFilter(kind=ui.table, marker="admin-container-jobs")
            for row in table.rows
        }


def _dashboard_payload(*, extra_group: bool = False) -> DashboardData:
    """A launcher payload with one job group, optionally a second."""
    groups = [
        JobContainerGroup(
            job_id="job-1",
            title="First question",
            status="completed",
            owner_email="owner@example.com",
            current_iteration=1,
            max_iterations=5,
            agent_container=_agent_container(),
        )
    ]
    if extra_group:
        groups.append(
            JobContainerGroup(
                job_id="job-2",
                title="Second question",
                status="running",
                owner_email="owner@example.com",
                current_iteration=3,
                max_iterations=5,
            )
        )
    return DashboardData(docker_available=True, job_groups=groups)


class _FakeNow(datetime):
    """A datetime whose ``now`` the test moves, standing in for the tick clock."""

    value: ClassVar[datetime]

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(cls.value.timestamp(), tz)


_CPU_PERCENT_12 = 12.34
_CPU_PERCENT_55 = 55.7
_MEMORY_BYTES_512_MB = 537_290_342
_MEMORY_LIMIT_BYTES = 8_589_934_592


class _FakeLauncher:
    """A launcher client reporting one container with fresh stats per call."""

    def __init__(self, entry: ContainerEntry) -> None:
        self.entry = entry
        self.cpu_percent = _CPU_PERCENT_12
        self.stats_calls = 0

    def health(self) -> dict[str, object]:
        return {"status": "ok"}

    def list_containers(self, labels: list[str]) -> list[ContainerEntry]:
        return [self.entry]

    def stats(self, ref: str) -> StatsResponse:
        self.stats_calls += 1
        # Each call drifts below display granularity, so only real changes redraw.
        return {
            "cpu_percent": self.cpu_percent + self.stats_calls * 1e-6,
            "memory_bytes": _MEMORY_BYTES_512_MB + self.stats_calls,
            "memory_limit_bytes": _MEMORY_LIMIT_BYTES,
        }


@pytest.mark.asyncio
async def test_a_running_container_tick_updates_only_when_displayed_values_change(
    database: Forwarder,
    test_engine: AsyncEngine,
    admin_with_a_pending_user: dict[str, str],
    served_page: ServedPage,
    wire_recorder: list[WireMessage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ticks of a running container whose live stats move below display
    granularity put nothing on the wire, and a change the panel renders
    sends exactly one update."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        job = Job(owner_id=None, research_question="Running container", status="running")
        db.add(job)
        await db.commit()
        await db.refresh(job)
        job_id = str(job.id)

    try:
        entry: ContainerEntry = {
            "id": "fake-container-1",
            "name": "openscientist-agent-job-7",
            "status": "running",
            "created": "2026-11-05T09:00:00+00:00",
            "labels": {"openscientist.type": "agent", "openscientist.job_id": job_id},
        }
        fake = _FakeLauncher(entry)
        monkeypatch.setattr(container_dashboard, "_get_launcher_client", lambda: fake)
        _FakeNow.value = datetime(2026, 11, 5, 9, 5, 1, tzinfo=UTC)
        monkeypatch.setattr(container_dashboard, "datetime", _FakeNow)

        client, _ = await served_page(
            admin_with_a_pending_user["token"], admin_page, lambda client: None
        )
        with client:
            await render_containers_panel(admin_with_a_pending_user["admin_id"])

        client.tab_id = "wire-test-socket"
        await drain_outbox(client)
        first = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
        assert first, "the panel's elements never reached the wire"

        timer = next(
            element
            for element in client.elements.values()
            if isinstance(element, ui.timer) and element.interval == 3.0
        )
        callback = timer.callback
        assert callback is not None

        async def tick() -> list[WireMessage]:
            wire_recorder.clear()
            with client:
                await callback()
            await drain_outbox(client)
            return [m for m in wire_recorder if m.event == "update" and m.room == client.id]

        _FakeNow.value += timedelta(seconds=0.1)
        sent = await tick()
        assert not sent, (
            f"uptime and CPU below display granularity sent "
            f"{sum(m.wire_bytes for m in sent)} wire bytes"
        )

        _FakeNow.value += timedelta(seconds=0.1)
        sent = await tick()
        assert not sent, (
            f"uptime and CPU below display granularity sent "
            f"{sum(m.wire_bytes for m in sent)} wire bytes"
        )

        _FakeNow.value += timedelta(seconds=1)
        sent = await tick()
        assert len(sent) == 1, f"a displayed uptime change sent {len(sent)} updates"

        fake.cpu_percent = _CPU_PERCENT_55
        sent = await tick()
        assert len(sent) == 1, f"a displayed CPU change sent {len(sent)} updates"

        entry["status"] = "exited"
        sent = await tick()
        assert len(sent) == 1, f"a status change sent {len(sent)} updates"
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Job).where(Job.id == job.id))
            await db.commit()


@pytest.mark.asyncio
async def test_an_unchanged_container_tick_sends_no_update_messages(
    database: Forwarder,
    admin_with_a_pending_user: dict[str, str],
    served_page: ServedPage,
    wire_recorder: list[WireMessage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 3 s tick whose container data did not change puts no update on the wire."""
    payloads: list[DashboardData] = [_dashboard_payload()]

    async def collect(access: AdminAccess, include_stats: bool = True) -> DashboardData:
        return payloads[0]

    monkeypatch.setattr(container_dashboard, "collect_dashboard_data", collect)

    client, _ = await served_page(
        admin_with_a_pending_user["token"], admin_page, lambda client: None
    )
    with client:
        await render_containers_panel(admin_with_a_pending_user["admin_id"])

    client.tab_id = "wire-test-socket"
    await drain_outbox(client)
    first = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
    assert first, "the panel's elements never reached the wire"

    timer = next(
        element
        for element in client.elements.values()
        if isinstance(element, ui.timer) and element.interval == 3.0
    )
    assert timer.callback is not None

    wire_recorder.clear()
    with client:
        await timer.callback()
    await drain_outbox(client)
    sent = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
    assert not sent, f"an unchanged tick sent {sum(m.wire_bytes for m in sent)} wire bytes"

    payloads[0] = _dashboard_payload(extra_group=True)
    with client:
        await timer.callback()
    await drain_outbox(client)
    resent = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
    assert resent, "a changed payload never reached the wire"


def _timers_with_interval(client: Client, interval: float) -> list[ui.timer]:
    return [
        element
        for element in client.elements.values()
        if isinstance(element, ui.timer) and element.interval == interval
    ]


def _deferred_containers_timer(client: Client) -> ui.timer:
    """The 0.1 s once timer the admin page schedules for the Containers panel."""
    for element in client.elements.values():
        callback = getattr(element, "callback", None)
        if (
            isinstance(element, ui.timer)
            and callback is not None
            and getattr(callback, "func", callback) is render_containers_panel
        ):
            return element
    raise AssertionError("the admin page scheduled no timer for the Containers panel")


def _dashboard_rendered(client: Client) -> bool:
    with client:
        return bool(list(ElementFilter(kind=ui.table, marker="admin-container-jobs")))


@pytest.mark.asyncio
async def test_a_signout_before_the_deferred_containers_render_renders_nothing(
    database: Forwarder,
    test_engine: AsyncEngine,
    admin_with_a_pending_user: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-out in another tab that clears the page's user storage and deletes
    the session row before the deferred Containers render runs must not make that
    render raise, and the render shows no container data and starts no tick."""
    token = admin_with_a_pending_user["token"]

    async def collect(access: AdminAccess, include_stats: bool = True) -> DashboardData:
        return _dashboard_payload()

    monkeypatch.setattr(container_dashboard, "collect_dashboard_data", collect)
    client, _ = await served_page(token, admin_page, lambda client: None)

    # Sign out in another tab: clear this browser's user storage and delete the
    # session row before the deferred render fires.
    app.storage.user.clear()
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Session).where(Session.token_hash == hash_session_token(token)))
        await db.commit()

    containers_timer = _deferred_containers_timer(client)
    assert containers_timer.callback is not None
    with client:
        await containers_timer.callback()

    assert not _dashboard_rendered(client)
    assert _timers_with_interval(client, 3.0) == []


def _token_dialog(client: Client) -> tuple[ui.input, ui.button, ui.dialog]:
    """The label field, the Create button and the dialog holding both."""
    page = list(client.layout.descendants())
    label = next(e for e in page if isinstance(e, ui.input) and e.label == "Reviewer Label")
    create = next(e for e in page if isinstance(e, ui.button) and e.text == "Create")
    return label, create, next(e for e in create.ancestors() if isinstance(e, ui.dialog))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "signed_out", "notice"),
    [
        ("   ", False, "Reviewer label is required"),
        ("Signed out reviewer", True, "You must be signed in"),
        # PostgreSQL stores no NUL in text, so the insert itself fails.
        ("Unstorable\x00reviewer", False, "Failed to create token. Please try again."),
    ],
    ids=["blank label", "signed out", "failed insert"],
)
async def test_a_refused_review_token_keeps_the_dialog_open_with_its_label(
    label: str,
    signed_out: bool,
    notice: str,
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_admin: tuple[User, str],
    signed_in_page: OpenPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal says why, creates nothing and leaves the admin where they
    were, able to correct the label and try again."""
    admin, token = signed_in_admin
    client = await signed_in_page(token, render_review_tokens_panel)
    label_input, button, dialog = _token_dialog(client)
    dialog.open()
    label_input.value = label
    if signed_out:
        with client:
            app.storage.user.clear()

    await fire_clicks(button, client, monkeypatch)

    notices = [data["message"] for _, kind, data in client.outbox.messages if kind == "notify"]
    assert notices == [notice]
    async with AsyncSession(test_engine) as db:
        created = await db.scalars(select(ReviewToken).where(ReviewToken.created_by_id == admin.id))
        assert created.all() == []
    shown = [e for e in client.layout.descendants() if isinstance(e, ui.dialog) and e.value]
    assert shown == [dialog]
    assert label_input.value == label
    assert button.enabled is True


@pytest.mark.asyncio
async def test_a_double_click_creates_exactly_one_review_token(
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_admin: tuple[User, str],
    signed_in_page: OpenPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clicks racing on the event loop commit exactly one review token
    and re-enable the Create button when the first call finishes."""
    admin, token = signed_in_admin
    label = f"Double click {uuid4().hex}"
    client = await signed_in_page(token, render_review_tokens_panel)
    label_input, button, create_dialog = _token_dialog(client)
    label_input.value = label

    await fire_click_twice(button, client, monkeypatch)

    async with AsyncSession(test_engine) as db:
        rows = (
            (await db.execute(select(ReviewToken).where(ReviewToken.label == label)))
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].created_by_id == admin.id
    assert button.enabled is True
    [created] = [e for e in client.layout.descendants() if isinstance(e, ui.dialog) and e.value]
    assert created._props.get("persistent") is True
    # A dialog inside a closed one never shows.
    assert create_dialog not in created.ancestors()


@pytest.mark.asyncio
async def test_the_token_dialog_always_opens_empty_and_without_an_error(
    database: Forwarder, signed_in_admin: tuple[User, str]
) -> None:
    async with user_simulation(root=require_auth(render_review_tokens_panel)) as browser:
        browser.http_client.cookies.set("session_token", signed_in_admin[1])
        await browser.open("/")
        await browser.should_see(marker="open-create-token", retries=50)
        assert browser.client is not None
        label, _, dialog = _token_dialog(browser.client)
        opener = browser.find(marker="open-create-token")
        opener.click()
        create = browser.find(kind=ui.button, content="Create")

        def reopened() -> tuple[bool, str | None, str | None]:
            opener.click()
            return dialog.value, label.value, label.error

        create.click()
        await browser.should_see("Reviewer label is required", retries=50)
        assert label.error == "Required"
        browser.find(kind=ui.button, content="Cancel").click()
        assert not dialog.value
        assert reopened() == (True, "", None)

        label.set_value("Unstorable\x00reviewer")
        create.click()
        await browser.should_see("Failed to create token. Please try again.", retries=50)
        assert (dialog.value, label.value) == (True, "Unstorable\x00reviewer")
        # A click outside only reports the dialog as closed.
        dialog.set_value(False)
        assert reopened() == (True, "", None)

        label.set_value("Reviewer 1")
        create.click()
        await browser.should_see("Review Token Created", retries=50)
        assert not dialog.value
        assert reopened() == (True, "", None)


@pytest.mark.asyncio
async def test_the_job_card_header_shows_the_spend_and_updates_on_a_tick(
    database: Forwarder,
    admin_with_a_pending_user: dict[str, str],
    served_page: ServedPage,
    wire_recorder: list[WireMessage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Containers tab's job card header shows the job's spend, and a
    spend change the panel renders reaches the browser on the next tick."""
    payloads: list[DashboardData] = [_spend_payload()]

    async def collect(access: AdminAccess, include_stats: bool = True) -> DashboardData:
        return payloads[0]

    monkeypatch.setattr(container_dashboard, "collect_dashboard_data", collect)

    client, _ = await served_page(
        admin_with_a_pending_user["token"], admin_page, lambda client: None
    )
    with client:
        await render_containers_panel(admin_with_a_pending_user["admin_id"])
    assert "$1.23" in _spend_badges(client)

    client.tab_id = "wire-test-socket"
    await drain_outbox(client)
    timer = next(
        element
        for element in client.elements.values()
        if isinstance(element, ui.timer) and element.interval == 3.0
    )
    assert timer.callback is not None

    wire_recorder.clear()
    payloads[0] = _spend_payload(spend_usd=2.5)
    with client:
        await timer.callback()
    await drain_outbox(client)
    sent = [m for m in wire_recorder if m.event == "update" and m.room == client.id]
    assert sent, "a spend change never reached the wire"
    assert "$2.50" in _spend_badges(client)


@pytest.mark.asyncio
async def test_the_container_card_reads_the_spend_from_the_cost_ledger(
    database: Forwarder,
    test_engine: AsyncEngine,
    admin_with_a_pending_user: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job's committed cost rows reach the card header through the real
    dashboard collection, on the admin session."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        job = Job(owner_id=None, research_question="Costed container", status="running")
        db.add(job)
        await db.commit()
        await db.refresh(job)
        job_id = str(job.id)
        db.add(
            CostRecord(
                job_id=job.id,
                operation_type="analysis",
                provider="anthropic",
                model="claude-sonnet-4-6",
                input_tokens=1000,
                output_tokens=500,
                cost_usd=0.42,
            )
        )
        await db.commit()

    try:
        entry: ContainerEntry = {
            "id": "spend-container-1",
            "name": "openscientist-agent-job-spend",
            "status": "running",
            "created": "2026-11-05T09:00:00+00:00",
            "labels": {"openscientist.type": "agent", "openscientist.job_id": job_id},
        }
        fake = _FakeLauncher(entry)
        monkeypatch.setattr(container_dashboard, "_get_launcher_client", lambda: fake)
        _FakeNow.value = datetime(2026, 11, 5, 9, 5, 1, tzinfo=UTC)
        monkeypatch.setattr(container_dashboard, "datetime", _FakeNow)

        client, _ = await served_page(
            admin_with_a_pending_user["token"], admin_page, lambda client: None
        )
        with client:
            await render_containers_panel(admin_with_a_pending_user["admin_id"])
        assert "$0.42" in _spend_badges(client)
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(CostRecord).where(CostRecord.job_id == job.id))
            await db.execute(delete(Job).where(Job.id == job.id))
            await db.commit()
