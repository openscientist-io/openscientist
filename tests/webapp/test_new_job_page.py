"""Tests for new job page helpers."""

import asyncio
import inspect
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import core, ui
from nicegui.client import Client
from nicegui.elements.upload_files import SmallFileUpload
from nicegui.events import GenericEventArguments, UploadEventArguments, handle_event
from nicegui.page import page
from nicegui.slot import Slot
from nicegui.testing import user_simulation
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, Session, User
from openscientist.exceptions import BudgetExceededError
from openscientist.job.types import JobStatus
from openscientist.webapp_components.components.common import place_toasts_below_header
from openscientist.webapp_components.pages.new_job import _build_upload_session_id, _submit_job
from openscientist.webapp_components.utils.session import (
    clear_uploaded_files,
    get_uploaded_files,
    upload_storage_root,
)
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.db_outage import Forwarder
from tests.webapp.conftest import OpenBrowser, OpenPage, fire_click_twice


@pytest_asyncio.fixture
async def signed_in_job_user(test_engine: AsyncEngine) -> AsyncIterator[tuple[User, str]]:
    """An approved non-admin with a live session, committed."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        user = User(email=f"submit-{uuid4().hex}@page.test", name="Submitter", is_approved=True)
        db.add(user)
        await db.flush()
        login, login_token = Session.issue(
            user_id=user.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield user, login_token
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id == user.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


def _upload_event(name: str, size_bytes: int, client: Client) -> UploadEventArguments:
    with client:
        upload = ui.upload()
    return UploadEventArguments(
        sender=upload,
        client=client,
        file=SmallFileUpload(name, "text/csv", b"x" * size_bytes),
    )


@pytest.fixture
def script_page_between_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(core, "script_client", Client(page("/")).__enter__())
    try:
        yield
        with Client(page("/")) as client:
            client.delete()
    finally:
        Slot.get_stack().pop()
        Slot.prune_stack()
        if core.script_client is not None:
            core.script_client.delete()


def test_build_upload_session_id_uses_user_and_client_id():
    """Upload session IDs should be scoped by user and websocket client."""
    client = SimpleNamespace(id="client-abc")
    session_id = _build_upload_session_id("user-123", client)
    assert session_id == "user-123:client-abc"


def test_build_upload_session_id_handles_missing_user_with_anonymous_prefix():
    """Anonymous fallback should still include client identity."""
    client = SimpleNamespace(id="client-xyz")
    session_id = _build_upload_session_id(None, client)
    assert session_id == "anonymous:client-xyz"


def test_submit_job_has_use_hypotheses_parameter():
    """_submit_job must accept use_hypotheses so the form toggle is wired in."""
    sig = inspect.signature(_submit_job)
    assert "use_hypotheses" in sig.parameters


def test_submit_job_has_coinvestigate_mode_at_top_level():
    """coinvestigate_mode must be a top-level parameter of _submit_job."""
    sig = inspect.signature(_submit_job)
    assert "coinvestigate_mode" in sig.parameters


class _RecordingJobManager:
    """A job manager that records its create_job calls without creating jobs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def create_job(self, **kwargs: object) -> None:
        self.calls.append(kwargs)


@pytest.mark.asyncio
async def test_submit_job_creates_the_job_and_opens_its_page(
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
) -> None:
    """Submitting a question creates the job for the user the session still
    belongs to and navigates them to the job's page."""
    user, token = signed_in_job_user
    recorder = _RecordingJobManager()

    class _Form:
        question: ui.textarea
        max_iterations: ui.number
        use_hypotheses: ui.switch
        coinvestigate_mode: ui.switch

    form = _Form()

    async def build() -> None:
        question = ui.textarea()
        question.value = "  Why do corals bleach?  "
        form.question = question
        form.max_iterations = ui.number(value=12)
        form.use_hypotheses = ui.switch(value=True)
        form.coinvestigate_mode = ui.switch(value=False)

    client = await signed_in_page(token, build)
    with client:
        await _submit_job(
            job_manager=recorder,
            session_id=f"{user.id}:success-test",
            research_question=form.question,
            max_iterations=form.max_iterations,
            use_hypotheses=form.use_hypotheses,
            coinvestigate_mode=form.coinvestigate_mode,
        )

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["research_question"] == "Why do corals bleach?"
    assert call["data_files"] == []
    assert call["max_iterations"] == 12
    assert call["use_hypotheses"] is True
    assert call["auto_start"] is True
    assert call["investigation_mode"] == "autonomous"
    assert call["owner_id"] == str(user.id)
    opened = [data for _target, kind, data in client.outbox.messages if kind == "open"]
    assert opened == [{"path": f"/job/{call['job_id']}", "new_tab": False}]


class _RefusingJobManager:
    """A job manager whose project has reached its monthly spend limit."""

    async def create_job(self, **kwargs: object) -> None:
        raise BudgetExceededError(
            "Project monthly spend limit of $50.00 reached: the project has spent $51.20."
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [False, True])
async def test_a_refused_job_names_its_limit_amount_only_where_costs_are_shown(
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    visible: bool,
) -> None:
    user, token = signed_in_job_user
    await set_admin_settings_row(test_engine, show_job_costs=visible)
    try:
        fields: dict[str, ui.element] = {}

        async def build() -> None:
            fields["question"] = ui.textarea(value="Why do corals bleach?")
            fields["max_iterations"] = ui.number(value=5)
            fields["use_hypotheses"] = ui.switch(value=False)
            fields["coinvestigate_mode"] = ui.switch(value=False)

        client = await signed_in_page(token, build)
        with client:
            await _submit_job(
                job_manager=_RefusingJobManager(),
                session_id=f"{user.id}:refused-test",
                research_question=fields["question"],  # type: ignore[arg-type]
                max_iterations=fields["max_iterations"],  # type: ignore[arg-type]
                use_hypotheses=fields["use_hypotheses"],  # type: ignore[arg-type]
                coinvestigate_mode=fields["coinvestigate_mode"],  # type: ignore[arg-type]
            )
    finally:
        await reset_admin_settings_row(test_engine)
    notices = [str(data) for _target, kind, data in client.outbox.messages if kind == "notify"]
    assert any("monthly" in notice for notice in notices)
    assert any("$50.00" in notice for notice in notices) is visible


@pytest.mark.asyncio
async def test_a_double_click_submits_exactly_one_job(
    database: Forwarder,
    test_engine: AsyncEngine,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clicks racing on the event loop create exactly one job, the way
    a double-clicked Start Discovery button would in a browser."""
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    user, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))

    client = await signed_in_page(token, new_job.new_job_page)
    question = next(e for e in client.layout.descendants() if isinstance(e, ui.textarea))
    question.value = "Why do corals bleach when the water warms?"
    button = next(
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.button) and e.text == "Start Discovery"
    )

    await fire_click_twice(button, client, monkeypatch)

    async with AsyncSession(test_engine) as db:
        rows = (await db.execute(select(Job).where(Job.owner_id == user.id))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == JobStatus.PENDING.value
    opened = [data for _target, kind, data in client.outbox.messages if kind == "open"]
    assert opened == [{"path": f"/job/{rows[0].id}", "new_tab": False}]


async def test_an_upload_over_the_rows_size_limit_is_rejected(
    test_engine: AsyncEngine,
    browser_client: OpenBrowser,
) -> None:
    """An upload over the row's max_file_size_mb is not recorded, is not saved,
    and the user is told the limit."""
    from openscientist.webapp_components.pages import new_job

    await set_admin_settings_row(test_engine, max_file_size_mb=1)
    session_id = "limit-reject:client-1"
    event = _upload_event("big.csv", 2 * 1024 * 1024, await browser_client(None))
    with patch.object(new_job, "ui") as mock_ui:
        await new_job._handle_upload(event, session_id)
    assert get_uploaded_files(session_id) == []
    assert not upload_storage_root().exists()
    assert mock_ui.notify.call_args.args[0] == "big.csv exceeds the maximum file size of 1 MB"
    assert mock_ui.notify.call_args.kwargs["type"] == "negative"


async def test_an_upload_under_the_rows_size_limit_is_recorded(
    test_engine: AsyncEngine,
    browser_client: OpenBrowser,
) -> None:
    """An upload under the row's limit is saved and recorded for the job."""
    from openscientist.webapp_components.pages import new_job

    await set_admin_settings_row(test_engine, max_file_size_mb=1)
    session_id = "limit-accept:client-1"
    event = _upload_event("small.csv", 1024, await browser_client(None))
    with patch.object(new_job, "ui") as mock_ui:
        await new_job._handle_upload(event, session_id)
    try:
        files = get_uploaded_files(session_id)
        assert [file["name"] for file in files] == ["small.csv"]
        assert files[0]["path"].read_bytes() == b"x" * 1024
        assert mock_ui.notify.call_args.kwargs["type"] == "positive"
    finally:
        clear_uploaded_files(session_id)


async def test_a_pending_account_gets_the_approval_notice_instead_of_the_form(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_page: OpenPage,
    monkeypatch: pytest.MonkeyPatch,
    script_page_between_requests: None,
) -> None:
    from openscientist import web_app
    from openscientist.webapp_components.pages import new_job

    monkeypatch.setattr(web_app, "get_job_manager", lambda: object())
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        pending = User(
            email=f"pending-{uuid4().hex}@page.test",
            name="Pending",
            created_at=datetime.now(UTC) - timedelta(days=2),
        )
        db.add(pending)
        await db.flush()
        login, token = Session.issue(
            user_id=pending.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    await set_admin_settings_row(test_engine)
    try:
        client = await signed_in_page(token, new_job.new_job_page)
        labels = [e.text for e in client.elements.values() if isinstance(e, ui.label)]
        buttons = [e.text for e in client.elements.values() if isinstance(e, ui.button)]
        assert "Your account is awaiting approval" in labels
        assert "You have been waiting for 2 days." in labels
        assert "Back to Jobs" in buttons
        assert not any(isinstance(e, ui.textarea) for e in client.elements.values())
    finally:
        await reset_admin_settings_row(test_engine)
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(User).where(User.id == pending.id))
            await db.commit()


async def test_the_page_shows_the_rows_file_size_limit(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    monkeypatch: pytest.MonkeyPatch,
    script_page_between_requests: None,
) -> None:
    """The uploader displays and enforces the admin row's per-file limit."""
    from openscientist import web_app
    from openscientist.webapp_components.pages import new_job

    await set_admin_settings_row(test_engine, max_file_size_mb=250)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: object())
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    _, token = signed_in_job_user

    try:
        client = await signed_in_page(token, new_job.new_job_page)
        upload = next(
            element for element in client.elements.values() if isinstance(element, ui.upload)
        )
        assert upload.props["label"] == "Upload Data Files (Optional - Max 250 MB per file)"
        assert upload.props["max-file-size"] == 250 * 1024 * 1024
        assert "max-total-size" not in upload.props
        assert upload.props["max-files"] == 100
        assert upload.props[":field-name"] == "file => encodeURIComponent(file.__key)"
        listener = next(
            listener for listener in upload._event_listeners.values() if listener.type == "rejected"
        )
        with client, patch.object(ui, "notify") as notify:
            handle_event(
                listener.handler, GenericEventArguments(sender=upload, client=client, args={})
            )
        assert "up to 250 MB per file" in notify.call_args.args[0]
        assert sum(isinstance(element, ui.textarea) for element in client.elements.values()) == 1
    finally:
        await reset_admin_settings_row(test_engine)


async def test_the_form_refuses_more_iterations_than_the_rows_cap(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    signed_in_page: OpenPage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_page_between_requests: None,
) -> None:
    """A cap the admin lowers while the page is open refuses the job with the
    new cap named."""
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    user, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    await set_admin_settings_row(test_engine, max_iterations=9)
    try:
        client = await signed_in_page(token, new_job.new_job_page)
        iterations = next(e for e in client.elements.values() if isinstance(e, ui.number))
        assert iterations.props["max"] == 9
        assert iterations.value == 9
        await set_admin_settings_row(test_engine, max_iterations=4)

        question = next(e for e in client.elements.values() if isinstance(e, ui.textarea))
        question.value = "Why do corals bleach when the water warms?"
        switches = [e for e in client.elements.values() if isinstance(e, ui.switch)]
        with client, patch.object(ui, "notify") as notify:
            await _submit_job(
                job_manager=manager,
                session_id=f"{user.id}:cap-test",
                research_question=question,
                max_iterations=iterations,
                use_hypotheses=switches[0],
                coinvestigate_mode=switches[1],
            )
    finally:
        await reset_admin_settings_row(test_engine)

    assert (
        notify.call_args.args[0] == "A job may run at most 4 iterations, and this one asks for 9."
    )
    assert notify.call_args.kwargs["type"] == "negative"
    async with AsyncSession(test_engine) as db:
        assert (await db.execute(select(Job).where(Job.owner_id == user.id))).first() is None


@pytest.mark.parametrize(
    ("typed", "iterations", "question_error", "iterations_error"),
    [
        ("short", 10, "Too short", None),
        ("  short      ", 10, "Too short", None),
        ("Why do corals bleach?", 99, None, "At most 20"),
        ("Why do corals bleach?", 1, None, "At least 2"),
        ("Why do corals bleach?", 3.5, None, "No decimals"),
        ("Why do corals bleach?", None, None, "Enter a number"),
        ("short", 99, "Too short", "At most 20"),
    ],
)
async def test_starting_with_a_field_error_focuses_the_first_one_and_keeps_what_was_typed(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typed: str,
    iterations: float | None,
    question_error: str | None,
    iterations_error: str | None,
) -> None:
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    user, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    await set_admin_settings_row(test_engine, max_iterations=20)
    try:
        async with user_simulation(root=new_job.new_job_page) as browser:
            browser.http_client.cookies.set("session_token", token)
            await browser.open("/")
            await browser.should_see("Start Discovery", retries=50)
            [question] = browser.find(ui.textarea).elements
            [number] = browser.find(ui.number).elements
            browser.find(ui.textarea).type(typed)
            number.value = iterations
            assert number.error is None
            browser.find(ui.number).trigger("blur")
            assert number.error == iterations_error

            focused: list[ui.element] = []
            for field in (question, number):
                monkeypatch.setattr(
                    field, "run_method", lambda name, *_, field=field: focused.append(field)
                )
            browser.find(kind=ui.button, content="Start Discovery").click()
            for _ in range(50):
                if focused or browser.notify.messages:
                    break
                await asyncio.sleep(0.1)

            assert focused == [question if question_error else number]
            assert (question.error, number.error) == (question_error, iterations_error)
            assert (question.value, number.value) == (typed, iterations)
            assert browser.notify.messages == []
    finally:
        await reset_admin_settings_row(test_engine)

    async with AsyncSession(test_engine) as db:
        assert (await db.execute(select(Job).where(Job.owner_id == user.id))).first() is None


@pytest.mark.parametrize("blank", ["", "   \n"])
async def test_starting_without_a_question_marks_the_field_until_the_user_types(
    test_engine: AsyncEngine,
    database: Forwarder,
    signed_in_job_user: tuple[User, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blank: str,
) -> None:
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    user, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(manager, "_run_job", lambda job_id, run_mode="discovery": None)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    message = "Please enter a research question"

    async with user_simulation(root=new_job.new_job_page) as browser:
        browser.http_client.cookies.set("session_token", token)
        await browser.open("/")
        await browser.should_see("Start Discovery", retries=50)
        [question] = browser.find(ui.textarea).elements
        assert question.error is None

        if blank:
            browser.find(ui.textarea).type(blank)
        with patch.object(question, "run_method", wraps=question.run_method) as run_method:
            browser.find(kind=ui.button, content="Start Discovery").click()
            for _ in range(50):
                if run_method.called or browser.notify.messages:
                    break
                await asyncio.sleep(0.1)
        assert question.error == message
        run_method.assert_called_once_with("focus")
        assert browser.notify.messages == []

        browser.find(ui.textarea).type("Why do corals bleach?")
        assert question.error is None

    async with AsyncSession(test_engine) as db:
        assert (await db.execute(select(Job).where(Job.owner_id == user.id))).first() is None


@pytest.mark.asyncio
async def test_a_refused_start_shows_its_toast_away_from_the_start_button(
    signed_in_job_user: tuple[User, str],
    test_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openscientist import web_app
    from openscientist.job_manager import JobManager
    from openscientist.webapp_components.pages import new_job

    _, token = signed_in_job_user
    manager = JobManager(jobs_dir=tmp_path)
    monkeypatch.setattr(web_app, "get_job_manager", lambda: manager)
    monkeypatch.setattr(new_job, "check_provider_config", lambda: (True, "Mock", None))
    monkeypatch.setattr(ui.notify, "__kwdefaults__", ui.notify.__kwdefaults__)
    place_toasts_below_header()

    try:
        async with user_simulation(root=new_job.new_job_page) as browser:
            browser.http_client.cookies.set("session_token", token)
            client = await browser.open("/")
            await browser.should_see("Start Discovery", retries=50)
            browser.find(ui.textarea).type("Why do corals bleach?")
            await set_admin_settings_row(test_engine, max_iterations=1)
            with patch.object(
                client.outbox, "enqueue_message", wraps=client.outbox.enqueue_message
            ) as sent:
                browser.find(kind=ui.button, content="Start Discovery").click()
                await browser.should_see("A job may run at most 1 iterations", retries=50)
    finally:
        await reset_admin_settings_row(test_engine)

    [toast] = [call.args[1] for call in sent.call_args_list if call.args[0] == "notify"]
    assert toast["position"] == "top-right"
