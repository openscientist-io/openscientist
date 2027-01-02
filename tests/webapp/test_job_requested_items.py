"""What the research question asks for, under the question on the job page,
and the dialog in which the owner or an edit share changes it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, JobShare, Session, User
from openscientist.job.repository import set_requested_items
from openscientist.job.types import JobStatus
from openscientist.requested_items import RequestedItem
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage, fire_clicks

_RECORDED = [
    {"kind": "deliverable", "label": "a disease picked from MONDO"},
    {"kind": "test", "label": "whether the segment is lamina-bound"},
]
_EDIT = "Change what the question asks for"


@pytest_asyncio.fixture
async def job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """A finished job with its recorded items, its owner, an edit share and a
    view share, each signed in."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        users = {
            role: User(email=f"{role}-{uuid4().hex}@asked.test", name=role, is_approved=True)
            for role in ("owner", "editor", "viewer")
        }
        db.add_all(users.values())
        await db.flush()
        row = Job(
            owner_id=users["owner"].id,
            research_question="Pick a disease from MONDO and test whether it is lamina-bound.",
            status="completed",
            current_iteration=2,
            max_iterations=2,
            requested_items=_RECORDED,
        )
        db.add(row)
        await db.flush()
        db.add_all(
            [
                JobShare(
                    job_id=row.id, shared_with_user_id=users["editor"].id, permission_level="edit"
                ),
                JobShare(
                    job_id=row.id, shared_with_user_id=users["viewer"].id, permission_level="view"
                ),
            ]
        )
        seeded = {"job_id": str(row.id)}
        for role, user in users.items():
            login, token = Session.issue(
                user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
            )
            db.add(login)
            seeded[role] = token
            seeded[f"{role}_id"] = str(user.id)
        await db.commit()
    yield seeded
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == row.id))
        await db.execute(delete(User).where(User.id.in_([user.id for user in users.values()])))
        await db.commit()


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    async def get_job(job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=JobStatus.COMPLETED)

    monkeypatch.setattr(
        web_app._state, "job_manager", SimpleNamespace(jobs_dir=tmp_path, get_job=get_job)
    )


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    shown: list[str] = []
    monkeypatch.setattr(ui, "notify", lambda message, **_kwargs: shown.append(str(message)))
    return shown


async def _open(served_page: ServedPage, token: str, job_id: str) -> Client:
    client, _ = await served_page(token, lambda: job_detail_page(job_id), lambda c: None)
    return client


def _marked[T: ui.element](client: Client, marker: str, kind: type[T]) -> list[T]:
    with client:
        return [e for e in client.elements.values() if marker in e._markers and isinstance(e, kind)]


def _shown_items(client: Client) -> list[tuple[str, str]]:
    shown = []
    for item in _marked(client, "requested-item", ui.element):
        label, badge = item.default_slot.children
        assert isinstance(label, ui.label) and isinstance(badge, ui.badge)
        shown.append((label.text, badge.text))
    return shown


def _button(client: Client, name: str) -> ui.button | None:
    with client:
        return next(
            (
                e
                for e in client.elements.values()
                if isinstance(e, ui.button)
                and (e.text == name or e.props.get("aria-label") == name)
            ),
            None,
        )


async def _click(client: Client, button: ui.element) -> None:
    """Run the synchronous click handler of ``button`` in its slot, then let the
    refresh it starts in the background run."""
    listener = next(iter(button._event_listeners.values()))
    assert listener.handler is not None
    with client, button.parent_slot or nullcontext():
        listener.handler(None)
    for _ in range(3):
        await asyncio.sleep(0)


async def _set(test_engine: AsyncEngine, job_id: str, **values: object) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(update(Job).where(Job.id == UUID(job_id)).values(**values))
        await db.commit()


async def _recorded(test_engine: AsyncEngine, job_id: str) -> list[dict[str, str]] | None:
    async with AsyncSession(test_engine) as db:
        return (
            await db.execute(select(Job.requested_items).where(Job.id == UUID(job_id)))
        ).scalar_one()


@pytest.mark.asyncio
async def test_a_view_share_sees_the_items_in_order_and_cannot_change_them(
    database: Forwarder, job: dict[str, str], served_page: ServedPage
) -> None:
    client = await _open(served_page, job["viewer"], job["job_id"])

    assert _shown_items(client) == [
        ("a disease picked from MONDO", "Deliverable"),
        ("whether the segment is lamina-bound", "Test"),
    ]
    assert _button(client, _EDIT) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "editor"])
async def test_the_owner_or_an_edit_share_changes_the_items(
    database: Forwarder,
    test_engine: AsyncEngine,
    job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[str],
    role: str,
) -> None:
    client = await _open(served_page, job[role], job["job_id"])
    edit = _button(client, _EDIT)
    assert edit is not None
    await fire_clicks(edit, client, monkeypatch)

    with client:
        _marked(client, "requested-kind", ui.select)[1].value = "deliverable"
    add = _button(client, "Add item")
    assert add is not None
    await _click(client, add)
    with client:
        _marked(client, "requested-label", ui.input)[
            2
        ].value = "  where the segment sits in the nucleus "
    await fire_clicks(_marked(client, "requested-save", ui.button)[0], client, monkeypatch)

    assert await _recorded(test_engine, job["job_id"]) == [
        {"kind": "deliverable", "label": "a disease picked from MONDO"},
        {"kind": "deliverable", "label": "whether the segment is lamina-bound"},
        {"kind": "deliverable", "label": "where the segment sits in the nucleus"},
    ]
    assert notices == ["Saved. The next report regeneration uses it."]


@pytest.mark.asyncio
async def test_moving_and_removing_items_keeps_the_order_shown(
    database: Forwarder,
    test_engine: AsyncEngine,
    job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[str],
) -> None:
    client = await _open(served_page, job["owner"], job["job_id"])
    edit = _button(client, _EDIT)
    assert edit is not None
    await fire_clicks(edit, client, monkeypatch)

    add = _button(client, "Add item")
    assert add is not None
    await _click(client, add)
    with client:
        _marked(client, "requested-label", ui.input)[2].value = "the segment drawn"
    await _click(client, _marked(client, "requested-up", ui.button)[2])
    await _click(client, _marked(client, "requested-remove", ui.button)[0])
    await fire_clicks(_marked(client, "requested-save", ui.button)[0], client, monkeypatch)

    assert await _recorded(test_engine, job["job_id"]) == [
        {"kind": "deliverable", "label": "the segment drawn"},
        {"kind": "test", "label": "whether the segment is lamina-bound"},
    ]


@pytest.mark.asyncio
async def test_a_running_job_opens_the_editor_with_what_the_agent_recorded_since(
    database: Forwarder,
    test_engine: AsyncEngine,
    job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _set(test_engine, job["job_id"], status="running", requested_items=None)
    client = await _open(served_page, job["owner"], job["job_id"])
    assert [label.text for label in _marked(client, "requested-none", ui.label)] == [
        "Nothing recorded yet."
    ]

    await _set(test_engine, job["job_id"], requested_items=_RECORDED)
    edit = _button(client, _EDIT)
    assert edit is not None
    await fire_clicks(edit, client, monkeypatch)

    assert [field.value for field in _marked(client, "requested-label", ui.input)] == [
        item["label"] for item in _RECORDED
    ]


@pytest.mark.asyncio
async def test_a_save_leaves_items_that_changed_after_the_editor_opened(
    database: Forwarder,
    test_engine: AsyncEngine,
    job: dict[str, str],
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[str],
) -> None:
    meanwhile = [{"kind": "test", "label": "whether the segment replicates late"}]
    client = await _open(served_page, job["owner"], job["job_id"])
    edit = _button(client, _EDIT)
    assert edit is not None
    await fire_clicks(edit, client, monkeypatch)

    await _set(test_engine, job["job_id"], requested_items=meanwhile)
    with client:
        _marked(client, "requested-label", ui.input)[0].value = "a disease picked from DOID"
    await fire_clicks(_marked(client, "requested-save", ui.button)[0], client, monkeypatch)

    assert await _recorded(test_engine, job["job_id"]) == meanwhile
    assert notices == [
        "Not saved, because the items changed since the dialog opened. The page now shows them."
    ]


@pytest.mark.asyncio
async def test_a_view_share_cannot_change_the_items(
    database: Forwarder, test_engine: AsyncEngine, job: dict[str, str]
) -> None:
    changed = await set_requested_items(
        job["job_id"],
        UUID(job["viewer_id"]),
        [RequestedItem(kind="deliverable", label="a disease picked from MONDO")],
        replacing=[RequestedItem.model_validate(item) for item in _RECORDED],
    )

    assert changed is False
    assert await _recorded(test_engine, job["job_id"]) == _RECORDED
