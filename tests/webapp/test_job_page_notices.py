"""The job page tells why a job was cancelled and when its findings cannot be
loaded."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from nicegui import ui
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import Finding, Job, Session, User
from openscientist.job.types import AGENT_TIMEOUT_PREFIX
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.job_detail import job_detail_page
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage

LabelsOf = Callable[..., Awaitable[list[str]]]


@pytest_asyncio.fixture
async def labels_of(
    database: Forwarder,
    test_engine: AsyncEngine,
    served_page: ServedPage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[LabelsOf]:
    """The labels on the page of a job with the given columns and findings,
    read as its owner."""
    monkeypatch.setattr(web_app._state, "job_manager", JobManager(jobs_dir=tmp_path))
    users: list[UUID] = []

    async def build(*findings: Finding, **columns: str | None) -> list[str]:
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            owner = User(email=f"owner-{uuid4().hex}@notices.test", name="Owner", is_approved=True)
            db.add(owner)
            await db.flush()
            users.append(owner.id)
            job = Job(owner_id=owner.id, research_question="What does the page say?", **columns)
            login, token = Session.issue(
                user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
            )
            db.add_all([job, login])
            await db.flush()
            for finding in findings:
                finding.job_id = job.id
            db.add_all(findings)
            await db.commit()
        client, _ = await served_page(token, lambda: job_detail_page(str(job.id)), lambda c: None)
        return [e.text for e in client.elements.values() if isinstance(e, ui.label)]

    yield build
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.owner_id.in_(users)))
        await db.execute(delete(User).where(User.id.in_(users)))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "shown"),
    [("Wrong dataset attached", "Wrong dataset attached"), (None, "No reason provided")],
)
async def test_a_cancelled_job_tells_why(
    labels_of: LabelsOf, reason: str | None, shown: str
) -> None:
    labels = await labels_of(status="cancelled", cancellation_reason=reason)
    assert "Job cancelled" in labels
    assert shown in labels


_UNAVAILABLE = "Knowledge state is unavailable. Please refresh the page."


@pytest.mark.asyncio
@pytest.mark.parametrize(("data", "unavailable"), [(["not an object"], True), ({}, False)])
async def test_a_finding_that_cannot_be_read_is_reported(
    labels_of: LabelsOf, data: object, unavailable: bool
) -> None:
    finding = Finding(
        iteration=1, text="A finding", finding_type="observation", source="agent", data=data
    )
    labels = await labels_of(finding, status="completed")
    assert (_UNAVAILABLE in labels) is unavailable


_NEW_JOB = "Start a new job with the same question and files"
_NEEDS_ADMIN = "This error requires administrator assistance."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "new_job_step"),
    [
        ("Agent container exited with code 1", _NEW_JOB),
        ("The connection was closed", _NEW_JOB),
        ("MCP failed", _NEW_JOB),
        ("Request timeout", "Start a new job with a simpler question or fewer iterations"),
        ("credentials.json is missing", f"{_NEW_JOB} once this is fixed"),
        (".env is missing", f"{_NEW_JOB} once this is fixed"),
        ("Permission denied", f"{_NEW_JOB} once this is fixed"),
        ("The model was not found", f"{_NEW_JOB} once this is fixed"),
        ("Monthly budget reached", "Start a new job with fewer iterations once there is budget"),
        ("Invalid API key", f"{_NEW_JOB} once this is fixed"),
        ("Rate limit reached", f"Wait a few minutes, then {_NEW_JOB[0].lower()}{_NEW_JOB[1:]}"),
        ("Billing is disabled", f"{_NEW_JOB} once this is fixed"),
        ("KeyError: 'column'", _NEW_JOB),
    ],
)
async def test_a_failed_job_lists_only_steps_its_reader_can_take(
    labels_of: LabelsOf, error: str, new_job_step: str
) -> None:
    labels = await labels_of(status="failed", error_message=error)
    steps = [text for bullet, text in pairwise(labels) if bullet == "•"]
    assert new_job_step in steps
    for step in steps:
        assert step.startswith(
            (
                "Start a new job",
                "Contact your",
                "If the problem",
                "Wait a few",
            )
        ), step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "KeyError: 'column' (raised in _load at knowledge_state.py:120)",
        "JSONDecodeError: Expecting value: line 1 column 1 (char 0) (raised in raw_decode at decoder.py:356)",
        "ValueError: Malformed CSV",
    ],
)
async def test_an_internal_error_does_not_blame_the_data_files(
    labels_of: LabelsOf, error: str
) -> None:
    labels = await labels_of(status="failed", error_message=error)
    assert "Unexpected error" in labels
    assert not [text for text in labels if "data files" in text]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            "JSONDecodeError: Expecting value: line 1 column 1 (char 0) (raised in raw_decode at decoder.py:356)",
            "Error: Expecting value: line 1 column 1 (char 0) (raised in raw_decode at decoder.py:356)",
        ),
        (
            "Iteration 2 failed: API Error: Could not reach api.anthropic.com. Try again later.",
            "API Error: Could not reach api.anthropic.com.",
        ),
        ("ValueError: no data in a.csv\nsecond line", "Error: no data in a.csv"),
        (
            "Iteration 2 failed: claude-sonnet-4.5 gave no answer. Try again later.",
            "Iteration 2 failed: claude-sonnet-4.5 gave no answer",
        ),
    ],
)
async def test_an_error_message_is_not_cut_at_a_dot_inside_a_name(
    labels_of: LabelsOf, error: str, shown: str
) -> None:
    assert shown in await labels_of(status="failed", error_message=error)


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", ["check_budget at budget.py:226", "connect at mcp_server.py:12"])
async def test_the_file_an_error_was_raised_in_does_not_choose_the_card(
    labels_of: LabelsOf, frame: str
) -> None:
    labels = await labels_of(status="failed", error_message=f"KeyError: 'x' (raised in {frame})")
    assert "Unexpected error" in labels


@pytest.mark.asyncio
async def test_an_unexpected_error_suggests_a_new_job_without_requiring_the_administrator(
    labels_of: LabelsOf,
) -> None:
    labels = await labels_of(status="failed", error_message="Agent container exited with code 1")
    steps = [text for bullet, text in pairwise(labels) if bullet == "•"]
    assert "Unexpected error" in labels
    assert steps == [
        _NEW_JOB,
        "If the problem persists, contact your administrator with the error details below",
    ]
    assert _NEEDS_ADMIN not in labels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "Agent image could not be pulled",
        "unavailable: the launcher at /run/launcher/launcher.sock could not be reached",
        "storage_reserve: The jobs filesystem has 512 MiB available, below its 1024 MiB reserve",
        "storage_reserve: Cannot read free space on the jobs filesystem",
        "OSError: [Errno 28] No space left on device (raised in write_text at pathlib.py:555)",
        'DiskFullError: could not extend file "base/16384/2691": No space left on device',
    ],
)
async def test_a_server_fault_asks_for_the_administrator_before_a_new_job(
    labels_of: LabelsOf, error: str
) -> None:
    labels = await labels_of(status="failed", error_message=error)
    steps = [text for bullet, text in pairwise(labels) if bullet == "•"]
    assert "Server error" in labels
    assert steps == [
        "Contact your administrator with the error details below",
        f"{_NEW_JOB} once this is fixed",
    ]
    assert _NEEDS_ADMIN in labels


@pytest.mark.asyncio
async def test_a_slow_launcher_still_asks_to_repeat_the_job(labels_of: LabelsOf) -> None:
    error = "unavailable: the launcher at /run/launcher/launcher.sock did not answer within 60s"
    labels = await labels_of(status="failed", error_message=error)
    assert _NEW_JOB in labels


@pytest.mark.asyncio
async def test_a_provider_error_does_not_send_the_owner_to_the_admin_billing_tab(
    labels_of: LabelsOf,
) -> None:
    labels = await labels_of(status="failed", error_message="Billing is disabled")
    assert "Cloud provider error" in labels
    assert not [text for text in labels if "billing page" in text.lower()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "Error code: 401 - authentication_error: invalid x-api-key",
        "Failed to authenticate. API Error: 401 invalid x-api-key",
        'API Error: 401 {"type":"error","error":{"type":"authentication_error",'
        '"message":"invalid x-api-key"}}',
    ],
)
async def test_a_rejected_api_key_asks_for_new_credentials(labels_of: LabelsOf, error: str) -> None:
    labels = await labels_of(status="failed", error_message=error)
    assert "Cloud provider error" in labels
    assert "Contact your administrator to update the API credentials" in labels
    assert _NEEDS_ADMIN in labels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "Error code: 429 - rate_limit_error: This request would go over the limit",
        "Error code: 429 - {'type': 'error', 'error': {'type': 'rate_limit_error'}}",
        'API Error: 429 {"type":"error","error":{"type":"rate_limit_error",'
        '"message":"This request would go over the limit"}}',
    ],
)
async def test_a_reached_rate_limit_asks_to_wait(labels_of: LabelsOf, error: str) -> None:
    labels = await labels_of(status="failed", error_message=error)
    assert "Cloud provider error" in labels
    assert f"Wait a few minutes, then {_NEW_JOB[0].lower()}{_NEW_JOB[1:]}" in labels
    assert _NEEDS_ADMIN not in labels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "shown", "title"),
    [
        (
            400,
            '{"type":"error","error":{"type":"invalid_request_error",'
            '"message":"Your credit balance is too low. Please go to Plans & Billing."}}',
            "invalid_request_error: Your credit balance is too low. Please go to Plans & Billing.",
            "Cloud provider error",
        ),
        (
            404,
            '{"type":"error","error":{"type":"not_found_error","message":"model: unknown-1"}}',
            "not_found_error: model: unknown-1",
            "Configuration error",
        ),
        (
            500,
            '{"error":{"message":"Internal server error"}} Try again later.',
            "Internal server error",
            "Runtime error",
        ),
        (
            400,
            '{"error":{"type":"invalid_request_error","message":"The JSON schema is invalid"}}',
            "invalid_request_error: The JSON schema is invalid",
            "Unexpected error",
        ),
    ],
)
async def test_an_api_error_shows_the_message_of_its_body(
    labels_of: LabelsOf, status: int, body: str, shown: str, title: str
) -> None:
    labels = await labels_of(
        status="failed", error_message=f"Iteration 3 failed: API Error: {status} {body}"
    )
    assert f"API Error: {status} {shown}" in labels
    assert title in labels


_DAILY_LIMIT = (
    "Project 24-hour spend limit of $5.00 reached: "
    "the project has spent $5.10 in the last 24 hours."
)
_HIDDEN_DAILY_LIMIT = "The project reached its 24-hour cost limit."
_HIDDEN_LIMIT = "The project reached its monthly cost limit."
_REFUSED_CALL = (
    'API Error: 400 {{"type": "error", "error": {{"type": "invalid_request_error", '
    '"code": "budget_exceeded", "message": "{}"}}}}'
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "limit"),
    [
        (f"Report generation failed: {_REFUSED_CALL.format(_HIDDEN_LIMIT)}", _HIDDEN_LIMIT),
        (f"Report generation failed: {_REFUSED_CALL.format(_DAILY_LIMIT)}", _HIDDEN_DAILY_LIMIT),
        (
            f"{_DAILY_LIMIT} The report phase then failed with ValueError: no report",
            _HIDDEN_DAILY_LIMIT,
        ),
        (f"{_HIDDEN_LIMIT} The report phase then failed with ValueError: no report", _HIDDEN_LIMIT),
    ],
)
async def test_a_reached_project_limit_asks_to_raise_it(
    labels_of: LabelsOf, error: str, limit: str
) -> None:
    labels = await labels_of(status="failed", error_message=error)
    assert limit in labels
    assert "Contact your administrator to increase the budget limits" in labels
    assert "Start a new job with fewer iterations once there is budget" in labels
    assert _NEW_JOB not in labels
    assert _NEEDS_ADMIN in labels


_UNPRICED_MODEL = "Model gpt-5.9 has no known price, so the budget cannot be enforced."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _UNPRICED_MODEL,
        f"Report generation failed: API Error: 403 {_UNPRICED_MODEL}",
        _REFUSED_CALL.format(_UNPRICED_MODEL),
    ],
)
async def test_a_model_without_a_price_does_not_ask_for_a_larger_budget(
    labels_of: LabelsOf, error: str
) -> None:
    labels = await labels_of(status="failed", error_message=error)
    steps = [text for bullet, text in pairwise(labels) if bullet == "•"]
    assert _UNPRICED_MODEL in labels
    assert steps == [
        "Contact your administrator to choose a model with a known price or remove the budget limits",
        f"{_NEW_JOB} once this is fixed",
    ]
    assert _NEEDS_ADMIN in labels


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "Report generation failed: The report prompt was too long for the model's context "
        "(last known context 182000 tokens).",
        "Iteration 4 failed: Prompt is too long",
        'Iteration 4 failed: API Error: 400 {"type":"error","error":{"type":'
        '"invalid_request_error","message":"prompt is too long: 213462 tokens > 200000 maximum"}}',
        "Iteration 4 failed: Codex ran out of room in the model's context window. Start a new "
        "thread or clear earlier history before retrying.",
        "Iteration 4 failed: Error code: 400 - {'error': {'code': 'context_length_exceeded', "
        "'message': \"This model's maximum context length is 128000 tokens.\"}}",
    ],
)
async def test_a_job_too_long_for_its_model_does_not_ask_to_repeat_it(
    labels_of: LabelsOf, error: str
) -> None:
    labels = await labels_of(status="failed", error_message=error)
    steps = [text for bullet, text in pairwise(labels) if bullet == "•"]
    assert "Job too long for the model" in labels
    assert steps == [
        "Start a new job with a simpler question or fewer iterations",
        "If the problem persists, contact your administrator about a model with a larger "
        "context window",
    ]
    assert _NEEDS_ADMIN not in labels


@pytest.mark.asyncio
async def test_a_job_out_of_time_does_not_ask_to_repeat_it(labels_of: LabelsOf) -> None:
    labels = await labels_of(status="failed", error_message=f"{AGENT_TIMEOUT_PREFIX} 6.0 hours")
    assert "Job timed out" in labels
    assert "The job ran longer than its time limit." in labels
    assert "Start a new job with a simpler question or fewer iterations" in labels
    assert "Contact your administrator about a longer time limit" in labels
    assert _NEW_JOB not in labels
    assert _NEEDS_ADMIN not in labels


@pytest.mark.asyncio
async def test_a_connection_out_of_time_still_asks_to_repeat_the_job(labels_of: LabelsOf) -> None:
    labels = await labels_of(
        status="failed", error_message="Iteration 1 failed: Connection timed out"
    )
    assert "Runtime error" in labels
    assert _NEW_JOB in labels
