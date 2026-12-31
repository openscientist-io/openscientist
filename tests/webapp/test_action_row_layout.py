"""The rows of the job page's Actions list, for every action type."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from nicegui import background_tasks, ui
from nicegui.client import Client
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import web_app
from openscientist.database.models import AnalysisLog, AnalysisLogOutput, Job, Session, User
from openscientist.job.types import JobStatus
from openscientist.webapp_components.pages.job_detail import job_detail_page
from openscientist.webapp_components.pages.job_detail.analysis_log import (
    RESULT_PREVIEW_CHARS,
    _action_icon,
    _action_times,
    _inline_output,
)
from tests.db_outage import Forwarder
from tests.webapp.conftest import ServedPage

LONG_OUTPUT = "line of result\n" * 200
SHORT_OUTPUT = "(312, 24)"
FAILED_INLINE_OUTPUT = "Error: object 'y' not found"

#: Every action type the tools log, in the order the page lists them.
_ACTIONS: tuple[dict[str, object], ...] = (
    {"action_type": "set_job_title", "description": "Lipid response to hypothermia"},
    {"action_type": "set_status", "description": "Loading the primary dataset"},
    {
        "action_type": "execute_code",
        "description": "Load the primary dataset",
        "input_data": {"code": "print(data.shape)", "language": "python"},
        "output": SHORT_OUTPUT,
        "duration_seconds": 2.4,
    },
    {
        "action_type": "execute_code",
        "description": "Profile carnosine by condition",
        "input_data": {"code": "data.describe()\nprint(data)", "language": "python"},
        "output": LONG_OUTPUT,
        "duration_seconds": 41.7,
    },
    {
        "action_type": "execute_code",
        "description": "Fit PCA on the expression matrix",
        "input_data": {"code": "from sklearn.decomposition import PCA\nprint(PCA(2))"},
        "output": "ValueError: could not convert string to float: 'n/a'\nTraceback (most recent call last):",
        "duration_seconds": 0.8,
        "success": False,
    },
    {"action_type": "add_hypothesis", "description": "Record H001"},
    {
        "action_type": "add_hypothesis",
        "description": "Record H001",
        "input_data": {"statement": "Hypothermia elevates carnosine levels in the plasma"},
    },
    {
        "action_type": "search_pubmed",
        "description": "Evidence for H001",
        "input_data": {"query": "carnosine neuroprotection hypothermia", "results_count": 14},
    },
    {
        "action_type": "search_pubmed",
        "description": "Search 1",
        "input_data": {"query": "metabolomics hypothermia rat", "results_count": 0},
    },
    {
        "action_type": "read_document",
        "description": "Read the protocol PDF",
        "input_data": {"file_path": "protocol.pdf"},
        "output": "STUDY PROTOCOL\n1. Animals were cooled to 33 C for 120 min.",
    },
    {
        "action_type": "update_hypothesis",
        "description": "Test H001",
        "input_data": {
            "hypothesis_id": "H001",
            "status": "supported",
            "result_summary": "t = 4.61, p = 0.003, d = 0.8",
        },
        "duration_seconds": 3.1,
    },
    {
        "action_type": "update_knowledge_state",
        "description": "Record the supported finding",
        "input_data": {
            "title": "Carnosine is elevated in hypothermic samples",
            "evidence": "p = 0.003, effect size 0.8",
        },
    },
    {
        "action_type": "run_phenix_tool",
        "description": "Full validation",
        "input_data": {"tool_name": "phenix.molprobity", "input_files": ["structure.pdb"]},
        "output": "MolProbity: 99.2% ideal rotamers.\nClashscore 2.1 (worst 1.8).",
        "duration_seconds": 12.1,
    },
    {
        "action_type": "compare_structures",
        "description": "Superpose experimental and predicted",
        "input_data": {"experimental_pdb": "exp.pdb", "predicted_pdb": "af.pdb"},
        "output": "RMSD (CA): 1.42 A over 201 residues",
    },
    {
        "action_type": "parse_alphafold_confidence",
        "description": "pLDDT profile",
        "input_data": {"alphafold_pdb": "af.pdb"},
        "output": "mean pLDDT 84.3, 2.1% of residues below 50",
    },
    {
        "action_type": "save_iteration_summary",
        "description": "Summarise iteration 1",
        "input_data": {"summary": "Carnosine is elevated in hypothermic samples."},
    },
    {"action_type": "fetch_dataset_metadata", "description": "Fetch GEO metadata"},
    {
        "action_type": "execute_code",
        "description": "Run the R model",
        "input_data": {"code": "fit <- lm(y ~ x)", "language": "r"},
        "output": FAILED_INLINE_OUTPUT,
        "duration_seconds": 0.3,
        "success": False,
    },
)

EXPECTED_ICONS = [
    "title",
    "info",
    "code",
    "code",
    "code",
    "psychology",
    "psychology",
    "search",
    "search",
    "description",
    "psychology",
    "bolt",
    "science",
    "compare_arrows",
    "insights",
    "summary",
    "more_horiz",
    "code",
]

#: The rows the standard renders as a plain column, the rest behind an expand.
PLAIN_DESCRIPTIONS = {
    "Lipid response to hypothermia",
    "Loading the primary dataset",
    "Record H001",
    "Superpose experimental and predicted",
    "pLDDT profile",
    "Summarise iteration 1",
    "Fetch GEO metadata",
}


def test_every_logged_action_type_gets_a_known_icon() -> None:
    types = [str(spec["action_type"]) for spec in _ACTIONS]
    assert [_action_icon(t) for t in types] == EXPECTED_ICONS


def test_short_single_line_output_is_inline_and_the_rest_is_not() -> None:
    assert _inline_output({"output": SHORT_OUTPUT}) == SHORT_OUTPUT
    assert _inline_output({"output": LONG_OUTPUT}) is None
    assert _inline_output({"output": "line one\nline two"}) is None
    assert _inline_output({}) is None


def test_times_are_the_clock_and_the_duration() -> None:
    stamp = datetime(2026, 11, 8, 14, 32, 5, tzinfo=UTC).isoformat()
    assert _action_times({"timestamp": stamp, "execution_time": 41.7}) == ("14:32:05", "41.7s")
    assert _action_times({"timestamp": stamp}) == ("14:32:05", None)
    assert _action_times({"execution_time": 2.0}) == (None, "2.0s")
    assert _action_times({}) == (None, None)


@pytest_asyncio.fixture
async def all_types_job(test_engine: AsyncEngine) -> AsyncIterator[dict[str, str]]:
    """A running job whose single iteration logs one of every action type."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = User(email=f"owner-{uuid4().hex}@rows.test", name="Owner", is_approved=True)
        db.add(owner)
        await db.flush()
        job = Job(
            owner_id=owner.id,
            research_question="Action rows question",
            status="running",
            current_iteration=1,
            max_iterations=3,
        )
        db.add(job)
        await db.flush()
        start = datetime.now(UTC) - timedelta(hours=1)
        rows = [
            AnalysisLog(
                job_id=job.id,
                iteration=1,
                step_number=number + 1,
                created_at=start + timedelta(minutes=number),
                output=(
                    AnalysisLogOutput(job_id=job.id, output=spec["output"])
                    if spec.get("output")
                    else None
                ),
                **{key: value for key, value in spec.items() if key != "output"},
            )
            for number, spec in enumerate(_ACTIONS)
        ]
        db.add_all(rows)
        login, login_token = Session.issue(
            user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        db.add(login)
        await db.commit()
    yield {
        "job_id": str(job.id),
        "token": login_token,
    }
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(Job).where(Job.id == job.id))
        await db.execute(delete(User).where(User.id == owner.id))
        await db.commit()


@pytest.fixture(autouse=True)
def _job_manager(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The page reads the job directory and the latest job from the job manager."""

    async def get_job(job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=JobStatus.RUNNING)

    monkeypatch.setattr(
        web_app._state, "job_manager", SimpleNamespace(jobs_dir=tmp_path, get_job=get_job)
    )


def _of_type[E: ui.element](client: Client, kind: type[E]) -> list[E]:
    with client:
        return [e for e in client.elements.values() if isinstance(e, kind) and not e.is_deleted]


def _marked(root: ui.element, marker: str) -> list[str]:
    """The texts of the labels under ``root`` with ``marker``."""
    return [e.text for e in root.descendants() if isinstance(e, ui.label) and marker in e._markers]


def _code_blocks(root: ui.element) -> list[str]:
    return [e.content for e in root.descendants() if isinstance(e, ui.code)]


def _expansion_named(client: Client, prefix: str) -> ui.expansion:
    """The expansion whose own text or header label starts with ``prefix``."""
    for expansion in _of_type(client, ui.expansion):
        if (expansion.props.get("label") or "").startswith(prefix):
            return expansion
        header = expansion.slots.get("header")
        if header and any(
            isinstance(child, ui.label) and child.text.startswith(prefix)
            for element in header.children
            for child in [element, *element.descendants()]
        ):
            return expansion
    raise AssertionError(f"no expansion starts with {prefix!r}")


async def _until(condition, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + 10
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"{what} within 10 s"
        await asyncio.sleep(0.02)


async def _served(served_page: ServedPage, all_types_job: dict[str, str]) -> Client:
    client, _ = await served_page(
        all_types_job["token"],
        lambda: job_detail_page(all_types_job["job_id"]),
        lambda c: None,
    )
    return client


async def _open_actions(client: Client) -> ui.expansion:
    """Open the iteration and its Actions list."""
    with client:
        expansion = _expansion_named(client, "Iteration 1:")
        before = set(background_tasks.running_tasks)
        expansion.value = True
    for task in background_tasks.running_tasks - before:
        await asyncio.wait_for(task, 10)
    actions = _expansion_named(client, "Actions")
    await _until(lambda: len(_marked(actions, "action-title")) == len(_ACTIONS), "every action row")
    return actions


def _row_of_title(actions: ui.element, title: str) -> ui.element:
    """The row of the action whose header shows ``title``, its first one when
    several share it."""
    for child in actions.descendants():
        if "action-row" in child._markers and title in _marked(child, "action-title"):
            return child
    raise AssertionError(f"no action row for {title!r}")


@pytest.mark.asyncio
async def test_every_action_renders_its_header_row(
    database: Forwarder, all_types_job: dict[str, str], served_page: ServedPage
) -> None:
    actions = await _open_actions(await _served(served_page, all_types_job))
    assert _marked(actions, "action-title") == [str(spec["description"]) for spec in _ACTIONS]
    tooltips = [e for e in actions.descendants() if isinstance(e, ui.tooltip)]
    assert [e.text for e in tooltips] == [str(spec["action_type"]) for spec in _ACTIONS]
    icons = [e.parent_slot.parent.props["name"] for e in tooltips if e.parent_slot]
    assert icons == [
        icon if spec.get("success", True) else "error"
        for icon, spec in zip(EXPECTED_ICONS, _ACTIONS, strict=True)
    ]
    texts = [e.text for e in actions.descendants() if isinstance(e, ui.label)]
    assert "2.4s" in texts and "41.7s" in texts


@pytest.mark.asyncio
async def test_entries_with_details_expand_and_the_rest_stay_plain(
    database: Forwarder, all_types_job: dict[str, str], served_page: ServedPage
) -> None:
    actions = await _open_actions(await _served(served_page, all_types_job))
    for spec in _ACTIONS:
        title = str(spec["description"])
        row = _row_of_title(actions, title)
        summaries = [e for e in row.descendants() if e.tag == "summary"]
        if title in PLAIN_DESCRIPTIONS:
            assert row.tag != "details" and not summaries, title
        else:
            assert row.tag == "details", title
            assert "open" not in row.props, f"{title} must start collapsed"
            [summary] = summaries
            assert _marked(summary, "action-title") == [title]


@pytest.mark.asyncio
async def test_short_output_shows_inline_and_long_output_is_capped(
    database: Forwarder, all_types_job: dict[str, str], served_page: ServedPage
) -> None:
    actions = await _open_actions(await _served(served_page, all_types_job))
    assert _marked(actions, "action-inline-output") == [
        SHORT_OUTPUT,
        "RMSD (CA): 1.42 A over 201 residues",
        "mean pLDDT 84.3, 2.1% of residues below 50",
        FAILED_INLINE_OUTPUT,
    ]
    blocks = _code_blocks(actions)
    assert LONG_OUTPUT[:RESULT_PREVIEW_CHARS] + "..." in blocks
    assert SHORT_OUTPUT not in blocks
    row = _row_of_title(actions, "Load the primary dataset")
    assert _code_blocks(row) == ["print(data.shape)"]


@pytest.mark.asyncio
async def test_a_failed_action_says_so_and_keeps_its_details(
    database: Forwarder, all_types_job: dict[str, str], served_page: ServedPage
) -> None:
    """The failure is in words for a screen reader, not only an icon."""
    actions = await _open_actions(await _served(served_page, all_types_job))
    for spec in _ACTIONS:
        row = _row_of_title(actions, str(spec["description"]))
        said = any(isinstance(e, ui.label) and e.text == "Failed" for e in row.descendants())
        assert said is not spec.get("success", True), spec["description"]
    code, output = _code_blocks(_row_of_title(actions, "Fit PCA on the expression matrix"))
    assert "sklearn.decomposition" in code
    assert output.startswith("ValueError: could not convert")
    texts = [
        e.text
        for e in _row_of_title(actions, "Fit PCA on the expression matrix").descendants()
        if isinstance(e, ui.label)
    ]
    assert texts[-2:] == ["Code", "Output"]


@pytest.mark.asyncio
async def test_a_language_other_than_python_is_named(
    database: Forwarder, all_types_job: dict[str, str], served_page: ServedPage
) -> None:
    actions = await _open_actions(await _served(served_page, all_types_job))
    row = _row_of_title(actions, "Run the R model")
    assert _marked(row, "action-inline-output") == [FAILED_INLINE_OUTPUT]
    texts = [e.text for e in row.descendants() if isinstance(e, ui.label)]
    assert texts[texts.index("Language") + 1] == "R"
