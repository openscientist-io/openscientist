"""Every icon-only button of a page carries an accessible name, which is its
tooltip's text when it has one."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import (
    Administrator,
    Dataset,
    Job,
    ReviewToken,
    Session,
    User,
    UserFeedback,
)
from openscientist.database.session import get_admin_session
from openscientist.datasets import DatasetText, register_dataset
from openscientist.job.types import JobInfo, JobStatus
from openscientist.job_manager import JobManager
from openscientist.webapp_components.components.banners import render_error_card
from openscientist.webapp_components.components.dialogs import (
    _render_selected_share_user,
    open_delete_dialog,
    render_share_dialog,
)
from openscientist.webapp_components.components.notifications import _render_ntfy_topic_details
from openscientist.webapp_components.pages.admin import (
    _show_token_created_dialog,
    render_orphaned_jobs_panel,
    render_review_tokens_panel,
    render_users_panel,
)
from openscientist.webapp_components.pages.api_keys import _show_key_created_dialog, api_keys_page
from openscientist.webapp_components.pages.datasets_list import dataset_detail_page
from openscientist.webapp_components.pages.datasets_panel import (
    _open_catalog_dialog,
    _open_grants_dialog,
    render_datasets_panel,
)
from openscientist.webapp_components.pages.feedback_panel import render_feedback_panel
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.jobs_list import jobs_page
from openscientist.webapp_components.pages.settings_panel import render_settings_panel
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage


@dataclass(frozen=True)
class _IconButton:
    icon: str
    name: str | None
    tooltip: str | None


class _TemplateButtons(HTMLParser):
    """The icon-only buttons of a Quasar slot template. A bound name and a
    tooltip in mustaches are both read as their Vue expression."""

    def __init__(self, template: str) -> None:
        super().__init__()
        self.buttons: list[_IconButton] = []
        self._button: dict[str, str | None] | None = None
        self._tooltip: str | None = None
        self._in_tooltip = False
        self.feed(template)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "q-btn":
            self._button, self._tooltip = dict(attrs), None
        elif tag == "q-tooltip" and self._button is not None:
            self._in_tooltip, self._tooltip = True, ""

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._in_tooltip and self._tooltip is not None:
            self._tooltip += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "q-tooltip":
            self._in_tooltip = False
        elif tag == "q-btn" and self._button is not None:
            button, self._button = self._button, None
            if "label" in button or ":label" in button:
                return
            tooltip = self._tooltip
            if tooltip is not None:
                tooltip = tooltip.strip().removeprefix("{{").removesuffix("}}").strip()
            self.buttons.append(
                _IconButton(
                    icon=button.get("icon") or button.get(":icon") or "",
                    name=button.get("aria-label") or button.get(":aria-label"),
                    tooltip=tooltip,
                )
            )


def _icon_buttons(client: Client) -> list[_IconButton]:
    elements = [e for e in client.elements.values() if isinstance(e, ui.element)]
    targets: dict[str, str] = {}
    for tooltip in elements:
        if isinstance(tooltip, ui.tooltip):
            anchor = tooltip.props.get("target")
            if anchor is None and tooltip.parent_slot is not None:
                anchor = f"#{tooltip.parent_slot.parent.html_id}"
            targets[str(anchor)] = tooltip.text
    found: list[_IconButton] = []
    for element in elements:
        if isinstance(element, ui.button) and not element.text:
            anchors: list[ui.element] = [element]
            if element.parent_slot is not None:
                anchors.append(element.parent_slot.parent)
            found.append(
                _IconButton(
                    icon=str(element.props.get("icon")),
                    name=element.props.get("aria-label"),
                    tooltip=next(
                        (targets[f"#{a.html_id}"] for a in anchors if f"#{a.html_id}" in targets),
                        None,
                    ),
                )
            )
        for slot in element.slots.values():
            if slot.template is not None:
                found.extend(_TemplateButtons(slot.template).buttons)
    return found


@dataclass(frozen=True)
class _World:
    token: str
    admin: UUID
    job: str
    dataset: UUID
    slug: str
    job_dir: Path


@pytest_asyncio.fixture
async def world(
    database: Forwarder,
    test_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[_World]:
    """A signed-in admin owning a completed job and a dataset, beside an
    orphaned job, a review token and a feedback message."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admin = User(email=f"admin-{uuid4().hex}@names.test", name="Admin", is_approved=True)
        db.add(admin)
        await db.flush()
        login, token = Session.issue(
            user_id=admin.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        job = Job(owner_id=admin.id, research_question="Owned question", status="completed")
        orphan = Job(owner_id=None, research_question="Orphaned question", status="completed")
        feedback = UserFeedback(user_id=admin.id, message="A message long enough to keep.")
        review = ReviewToken(token_hash=uuid4().hex, label="Reviewer", created_by_id=admin.id)
        db.add_all([Administrator(user_id=admin.id), login, job, orphan, feedback, review])
        await db.commit()
    slug = f"names-{uuid4().hex[:8]}"
    async with get_admin_session() as session:
        dataset = await register_dataset(
            session,
            slug=slug,
            text=DatasetText(name="Liver atlas", description="Hepatocytes.", agent_notes=""),
            measure={"key": slug, "size_bytes": 1000, "file_count": 1, "entries": []},
            admin_id=admin.id,
        )

    async def get_job(job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=JobStatus.COMPLETED)

    monkeypatch.setattr(
        web_app._state,
        "job_manager",
        SimpleNamespace(
            jobs_dir=tmp_path, get_job=get_job, ACTIVE_STATUSES=JobManager.ACTIVE_STATUSES
        ),
    )
    yield _World(token, admin.id, str(job.id), dataset.id, slug, tmp_path)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(UserFeedback).where(UserFeedback.id == feedback.id))
        await db.execute(delete(ReviewToken).where(ReviewToken.id == review.id))
        await db.execute(delete(Dataset).where(Dataset.id == dataset.id))
        await db.execute(delete(Job).where(Job.id.in_([job.id, orphan.id])))
        await db.execute(delete(User).where(User.id == admin.id))
        await db.commit()


async def _nothing() -> None:
    return None


async def _error_card(world: _World) -> None:
    render_error_card(
        {"category": "auth", "title": "Failed", "message": "It failed.", "raw": "401"},
        JobInfo(
            job_id=world.job,
            research_question="Q?",
            status=JobStatus.FAILED,
            created_at="2026-01-01T00:00:00",
        ),
        world.job_dir,
    )


async def _selected_share_user(world: _World) -> None:
    _render_selected_share_user(ui.column(), "ada@names.test", "Ada", lambda: None)


async def _delete_dialog(world: _World) -> None:
    job = JobInfo(
        job_id=world.job,
        research_question="Q?",
        status=JobStatus.QUEUED,
        created_at="2026-01-01T00:00:00",
    )
    manager = web_app.get_job_manager()
    with patch.object(manager, "get_job", AsyncMock(return_value=job)):
        await open_delete_dialog(world.job, manager)


async def _share_dialog(world: _World) -> None:
    render_share_dialog(world.job)


async def _ntfy_topic(world: _World) -> None:
    _render_ntfy_topic_details("topic")


_PAGES: list[tuple[str, Callable[[_World], Awaitable[None]], dict[str, str]]] = [
    (
        "jobs",
        lambda world: jobs_page(),
        {
            "menu": "Open navigation menu",
            "share": "Tick exactly one job to share it",
            "delete": "Delete the ticked jobs",
        },
    ),
    (
        "job",
        lambda world: job_detail_page(world.job),
        {
            "notifications": "Configure push notifications",
            "share": "Share job",
            "delete": "Delete job",
            "send": "Send message",
        },
    ),
    ("delete dialog", _delete_dialog, {"close": "Close"}),
    ("share dialog", _share_dialog, {"delete": "Revoke the ticked shares"}),
    ("selected share user", _selected_share_user, {"close": "Remove selected user"}),
    ("error card", _error_card, {"content_copy": "Copy to clipboard"}),
    ("notification topic", _ntfy_topic, {"content_copy": "Copy topic"}),
    (
        "dataset",
        lambda world: dataset_detail_page(world.slug),
        {"content_copy": "Copy to clipboard"},
    ),
    (
        "admin datasets",
        lambda world: render_datasets_panel(),
        {
            "group": "Tick exactly one dataset to see who has access",
            "library_add": "Tick exactly one dataset to add a version",
            "edit": "Tick exactly one dataset to edit what the agent reads",
            "delete": "Tick exactly one dataset to delete it",
        },
    ),
    (
        "dataset access",
        lambda world: _open_grants_dialog(world.dataset, "Liver atlas", _nothing),
        {
            "delete": "Remove the access of the ticked users",
            "person_add": "Give the ticked users access",
        },
    ),
    (
        "dataset catalog",
        lambda world: _open_catalog_dialog(_nothing),
        {"download": "props.row.state === 'failed' ? 'Download again' : 'Download'"},
    ),
    (
        "admin feedback",
        lambda world: render_feedback_panel(str(world.admin)),
        {
            "mark_email_read": "Mark the ticked messages, or every message listed, as read",
            "mark_email_unread": "Mark the ticked messages as unread",
            "delete": "Delete the ticked messages",
        },
    ),
    ("API keys", lambda world: api_keys_page(), {"block": "Revoke the ticked active keys"}),
    ("admin users", lambda world: render_users_panel(), {}),
    (
        "orphaned jobs",
        lambda world: render_orphaned_jobs_panel(),
        {"person_add": "Assign the ticked jobs to a user"},
    ),
    (
        "review tokens",
        lambda world: render_review_tokens_panel(),
        {"block": "Revoke the ticked tokens"},
    ),
    (
        "review token created",
        lambda world: _show_token_created_dialog("https://names.test/review"),
        {"content_copy": "Copy to clipboard"},
    ),
    (
        "API key created",
        lambda world: _show_key_created_dialog("name:secret"),
        {"content_copy": "Copy to clipboard"},
    ),
    (
        "admin settings",
        lambda world: render_settings_panel(),
        {"delete": "Remove the ticked domains"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("build", "expected"),
    [pytest.param(build, expected, id=page) for page, build, expected in _PAGES],
)
async def test_every_icon_button_is_named_after_its_tooltip(
    world: _World,
    served_page: ServedPage,
    build: Callable[[_World], Awaitable[None]],
    expected: dict[str, str],
) -> None:
    client, _ = await served_page(world.token, partial(build, world), lambda client: None)
    buttons = _icon_buttons(client)
    assert buttons
    assert [button for button in buttons if not button.name] == []
    assert [b for b in buttons if b.tooltip is not None and b.tooltip != b.name] == []
    assert expected.items() <= {(button.icon, button.name) for button in buttons}
