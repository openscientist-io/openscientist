"""The research question card of the job page: the question as the scientist
wrote it with a Show more for a long question, and the attached files below it
ten at a time, images shown inline and other files as links."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from nicegui.client import Client
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Job, JobDataFile, Session, User
from openscientist.job.types import JobStatus
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.job_detail.prompt import (
    _ATTACHMENT_ITEM_SLOT,
    _COLLAPSED_CLASSES,
    attachment_url,
)
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage

_JOB = "0190b6c4-0000-7000-8000-000000000001"


def test_attachment_url_quotes_the_path() -> None:
    assert attachment_url(_JOB, "data/fig 1.png") == f"/web/jobs/{_JOB}/files/data/fig%201.png"


#: The utilities these tests lay out, which the layout engine does not
#: generate as the browser does.
_TAILWIND_SHIM = """
<style>
.whitespace-pre-wrap { white-space: pre-wrap; }
.wrap-anywhere { overflow-wrap: anywhere; }
.max-h-56 { max-height: 14rem; }
.max-w-full { max-width: 100%; }
</style>
"""

_QUESTION = "Aims: compare the bands in counts.csv, see fig 1.png"


async def _seed(
    test_engine: AsyncEngine,
    *,
    question: str,
    is_public: bool,
    agent_status: str | None = None,
    extra_files: int = 0,
) -> tuple[dict[str, str], tuple[UUID, UUID]]:
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"owner-{uuid4().hex}@prompt.test", name="Owner", is_approved=True)
        reader = User(email=f"reader-{uuid4().hex}@prompt.test", name="Reader", is_approved=True)
        db.add_all([owner, reader])
        await db.flush()
        job = Job(
            owner_id=owner.id,
            research_question=question,
            status="running",
            current_iteration=1,
            max_iterations=5,
            is_public=is_public,
            agent_status=agent_status,
        )
        db.add(job)
        await db.flush()
        for name, file_type, mime in (
            ("fig 1.png", "image", "image/png"),
            ("blot.jpg", "image", "image/jpeg"),
            ("counts.csv", "csv", "text/csv"),
            ("notes.pdf", "pdf", "application/pdf"),
            *((f"table-{index:02d}.csv", "csv", "text/csv") for index in range(extra_files)),
        ):
            db.add(
                JobDataFile(
                    job_id=job.id,
                    filename=name,
                    file_path=f"data/{name}",
                    file_type=file_type,
                    file_size=2048,
                    mime_type=mime,
                )
            )
        owner_login, owner_login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        reader_login, reader_login_token = Session.issue(
            user_id=reader.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add_all([owner_login, reader_login])
        await db.commit()
    return (
        {
            "job_id": str(job.id),
            "owner_token": owner_login_token,
            "reader_token": reader_login_token,
        },
        (owner.id, reader.id),
    )


async def _cleanup(
    test_engine: AsyncEngine, seeded: dict[str, str], users: tuple[UUID, UUID]
) -> None:
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == UUID(seeded["job_id"])))
        await db.execute(delete(User).where(User.id.in_(users)))
        await db.commit()


@pytest_asyncio.fixture
async def question_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    seeded, users = await _seed(test_engine, question=_QUESTION, is_public=True)
    yield seeded
    await _cleanup(test_engine, seeded, users)


@pytest_asyncio.fixture
async def crowded_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    seeded, users = await _seed(test_engine, question=_QUESTION, is_public=False, extra_files=8)
    yield seeded
    await _cleanup(test_engine, seeded, users)


@pytest_asyncio.fixture
async def short_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    seeded, users = await _seed(
        test_engine, question="Does X bind Y?", is_public=False, agent_status="Thinking"
    )
    yield seeded
    await _cleanup(test_engine, seeded, users)


@pytest_asyncio.fixture
async def long_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    paragraphs = " ".join(f"Paragraph {i} " + "word " * 60 for i in range(12))
    seeded, users = await _seed(
        test_engine, question=f"A long question. {paragraphs}", is_public=False
    )
    yield seeded
    await _cleanup(test_engine, seeded, users)


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The page reads the job directory and the latest job from the job manager."""

    async def get_job(job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=JobStatus.RUNNING)

    monkeypatch.setattr(
        web_app._state, "job_manager", SimpleNamespace(jobs_dir=tmp_path, get_job=get_job)
    )


async def _build(served_page: ServedPage, token: str, job_id: str) -> Client:
    client, _ = await served_page(token, lambda: job_detail_page(job_id), lambda c: None)
    return client


def _elements[T](client: Client, kind: type[T]) -> list[T]:
    with client:
        return [e for e in client.elements.values() if isinstance(e, kind)]


def _question_label(client: Client) -> ui.label:
    return next(e for e in _elements(client, ui.label) if "prompt-question" in e._markers)


def _button(client: Client, text: str) -> ui.button | None:
    return next((e for e in _elements(client, ui.button) if e.text == text), None)


def _body(client: Client) -> ui.element:
    with client:
        return next(e for e in client.elements.values() if "prompt-body" in e._markers)


def _is_collapsed(client: Client) -> bool:
    return set(_COLLAPSED_CLASSES.split()) <= set(_body(client).classes)


def _click(client: Client, button: ui.button) -> None:
    listener = next(iter(button._event_listeners.values()))
    assert listener.handler is not None
    with client, button.parent_slot or nullcontext():
        listener.handler(None)


def _attachment_table(client: Client) -> ui.table | None:
    return next((e for e in _elements(client, ui.table) if "attachments" in e._markers), None)


def _attachments(client: Client) -> list[tuple[str, str, bool, str]]:
    """The page of attachments shown, each as its name, link, whether it shows
    inline as an image, and its icon."""
    table = _attachment_table(client)
    if table is None or not table.visible:
        return []
    return [(row["name"], row["url"], row["image"], row["icon"]) for row in table.rows]


@pytest.mark.asyncio
async def test_the_owner_sees_the_question_as_written(
    database: Forwarder, question_job: dict[str, str], served_page: ServedPage
) -> None:
    client = await _build(served_page, question_job["owner_token"], question_job["job_id"])

    assert _question_label(client).text == _QUESTION


@pytest.mark.asyncio
async def test_attached_images_show_inline_and_other_files_as_links_in_upload_order(
    database: Forwarder, question_job: dict[str, str], served_page: ServedPage
) -> None:
    job_id = question_job["job_id"]
    client = await _build(served_page, question_job["owner_token"], job_id)

    assert _attachments(client) == [
        ("fig 1.png", attachment_url(job_id, "data/fig 1.png"), True, "fa-file"),
        ("blot.jpg", attachment_url(job_id, "data/blot.jpg"), True, "fa-file"),
        ("counts.csv", attachment_url(job_id, "data/counts.csv"), False, "fa-file-csv"),
        ("notes.pdf", attachment_url(job_id, "data/notes.pdf"), False, "fa-file-pdf"),
    ]


@pytest.mark.asyncio
async def test_many_attachments_show_ten_at_a_time(
    database: Forwarder, crowded_job: dict[str, str], served_page: ServedPage
) -> None:
    client = await _build(served_page, crowded_job["owner_token"], crowded_job["job_id"])

    names = [name for name, _, _, _ in _attachments(client)]
    assert names == [
        "fig 1.png",
        "blot.jpg",
        "counts.csv",
        "notes.pdf",
        *(f"table-{index:02d}.csv" for index in range(6)),
    ]
    table = _attachment_table(client)
    assert table is not None
    assert table.pagination["rowsNumber"] == 12


@pytest.mark.asyncio
async def test_a_public_reader_gets_no_attachments(
    database: Forwarder, question_job: dict[str, str], served_page: ServedPage
) -> None:
    client = await _build(served_page, question_job["reader_token"], question_job["job_id"])

    assert _question_label(client).text == _QUESTION
    assert "/web/jobs/" not in _question_label(client).text
    assert _attachment_table(client) is None


@pytest.mark.asyncio
async def test_a_short_question_has_no_show_more(
    database: Forwarder, short_job: dict[str, str], served_page: ServedPage
) -> None:
    client = await _build(served_page, short_job["owner_token"], short_job["job_id"])

    assert _button(client, "Show more") is None
    assert not _is_collapsed(client)


@pytest.mark.asyncio
async def test_a_long_question_is_collapsed_behind_show_more(
    database: Forwarder, long_job: dict[str, str], served_page: ServedPage
) -> None:
    client = await _build(served_page, long_job["owner_token"], long_job["job_id"])

    assert _is_collapsed(client)
    more = _button(client, "Show more")
    assert more is not None
    _click(client, more)
    assert not _is_collapsed(client)
    assert more.text == "Show less"
    _click(client, more)
    assert _is_collapsed(client)
    assert more.text == "Show more"


@pytest.mark.asyncio
@pytest.mark.requires_weasyprint
async def test_the_question_aligns_left_and_breaks_a_long_word(
    database: Forwarder, question_job: dict[str, str], served_page: ServedPage
) -> None:
    """Justifying pulls the words of a narrow phone card apart, and a word
    longer than the card still has to stay inside it."""
    from tests.webapp.css_layout import box_by_id, layout

    client = await _build(served_page, question_job["owner_token"], question_job["job_id"])
    classes = " ".join(_question_label(client).classes)
    boxes = layout(
        f'<div id="para" class="{classes}">Does {"metabolomics" * 10} matter?</div>',
        _TAILWIND_SHIM,
        quasar=True,
        page_width=390,
    )
    paragraph = box_by_id(boxes, "para")
    assert paragraph.style["text_align_all"] in ("start", "left")
    assert all(
        text.width <= paragraph.width for line in paragraph.children for text in line.children
    )


def _image_data_uri(width: int, height: int) -> str:
    import base64
    import io

    from PIL import Image

    image = Image.new("RGB", (width, height), (190, 18, 60))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


@pytest.mark.requires_weasyprint
def test_a_tall_attached_image_is_capped_without_distorting_its_ratio() -> None:
    """A portrait figure fits the height cap by shrinking to keep its ratio,
    not by stretching a full width at a clamped height."""
    from tests.webapp.css_layout import box_by_id, layout

    image = re.search(r'<img class="([^"]+)"', _ATTACHMENT_ITEM_SLOT)
    assert image is not None
    fragment = (
        '<div id="prompt">'
        f'<img id="tall" class="{image[1]}" src="{_image_data_uri(200, 1000)}" '
        'alt="Tall"></div>'
    )
    boxes = layout(fragment, _TAILWIND_SHIM, quasar=True)
    box = box_by_id(boxes, "tall")
    assert box.height <= 14 * 16
    assert box.width / box.height == pytest.approx(200 / 1000, rel=0.01)
