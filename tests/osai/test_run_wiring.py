"""A run launched from a plan, as the orchestrator sets it up from its job row:
its role in the prompts, the tools it goes without and the skills it reads."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.agent.base import WORKFLOW_CATEGORY
from openscientist.database import async_session_local
from openscientist.database.models import Job, Skill
from openscientist.job.types import JobInfo, JobKind, JobStatus
from openscientist.orchestrator.discovery import (
    _build_and_prepare_executor,
    _load_runtime_context,
)
from openscientist.osai.agents import AGENT_PROFILES
from openscientist.osai.plan import RunBrief, SiblingRun
from openscientist.osai.tools import SELECTABLE_TOOLS
from openscientist.settings import clear_settings_cache
from tests.agent.test_chat_context_budget import isolated_cli  # noqa: F401


@pytest.fixture
def settings_rebuilt() -> Generator[None, None, None]:
    """Settings read from the test's environment, and none of it left cached
    after the test: set up before monkeypatch, so torn down after its undo."""
    yield
    clear_settings_cache()


# The executor's provider reads the fake key from settings built after it is set.
pytestmark = pytest.mark.usefixtures("settings_rebuilt", "isolated_cli")


@dataclass(frozen=True)
class Skills:
    workflow: str
    chosen: str
    other: str


@dataclass(frozen=True)
class RunJob:
    job_dir: Path
    brief: RunBrief
    skills: Skills


def _brief(chosen_skill: str) -> RunBrief:
    return RunBrief(
        plan_title="Gut microbes and anxiety",
        plan_question="How do gut microbes change anxiety-like behaviour in adult mice?",
        run_key="critique",
        run_title="Critique of the evidence",
        agent="critic",
        objective="A list of the weakest claims, each with the PMID it rests on",
        skills=[chosen_skill],
        tools=["search_pubmed"],
        siblings=[SiblingRun(key="lit-a", title="Mechanisms", agent="literature-scout")],
    )


def _skill(category: str, name: str) -> Skill:
    return Skill(
        name=name,
        slug=f"{name.lower().replace(' ', '-')}-{uuid4().hex[:8]}",
        category=category,
        description=f"{name} for tests",
        content=f"# {name}\n",
        tags=[],
        content_hash=uuid4().hex,
        is_enabled=True,
    )


async def _job(job_dir: Path, brief: RunBrief | None) -> None:
    async with async_session_local() as session:
        session.add(
            Job(
                id=UUID(job_dir.name),
                research_question="Which claims about gut microbes and anxiety hold up?",
                description="Focus on germ-free mouse studies.",
                status="running",
                brief=brief.model_dump(mode="json") if brief is not None else None,
            )
        )
        await session.commit()


@pytest.fixture
async def run_skills(
    test_database_url: str, _apply_migrations_once: None
) -> AsyncGenerator[Skills, None]:
    rows = [
        _skill(WORKFLOW_CATEGORY, "Discovery loop"),
        _skill("literature", "Systematic search"),
        _skill("statistics", "Mixed models"),
    ]
    async with async_session_local() as session:
        session.add_all(rows)
        await session.commit()
    workflow, chosen, other = (f"{row.category}--{row.slug}" for row in rows)
    try:
        yield Skills(workflow=workflow, chosen=chosen, other=other)
    finally:
        async with async_session_local() as session:
            await session.execute(delete(Skill).where(Skill.id.in_([row.id for row in rows])))
            await session.commit()


@pytest.fixture
async def job_dir(tmp_path: Path) -> AsyncGenerator[Path, None]:
    job_id = uuid4()
    path = tmp_path / str(job_id)
    path.mkdir()
    try:
        yield path
    finally:
        async with async_session_local() as session:
            await session.execute(delete(Job).where(Job.id == job_id))
            await session.commit()


@pytest.fixture
async def run_job(job_dir: Path, run_skills: Skills) -> RunJob:
    brief = _brief(run_skills.chosen)
    await _job(job_dir, brief)
    return RunJob(job_dir=job_dir, brief=brief, skills=run_skills)


async def _prepared(job_dir: Path) -> tuple[dict[str, Any], Any]:
    clear_settings_cache()
    runtime = await _load_runtime_context(job_dir)
    executor = await _build_and_prepare_executor(job_dir, runtime, "running")
    await executor.shutdown()
    return runtime, executor


def _written_skills(job_dir: Path) -> set[str]:
    return {path.stem for path in (job_dir / ".claude" / "skills").glob("*.md")}


async def test_a_runs_prompts_carry_its_role_after_the_scientists_notes(
    run_job: RunJob,
) -> None:
    clear_settings_cache()
    runtime = await _load_runtime_context(run_job.job_dir)

    assert runtime["kind"] is JobKind.DISCOVERY
    assert runtime["brief"] == run_job.brief
    description = runtime["description"]
    notes, role = description.split("\n\n", 1)
    assert notes == "Focus on germ-free mouse studies."
    assert role.startswith("## Your role in this research plan\n")
    assert 'one run of the research plan "Gut microbes and anxiety"' in role
    assert 'You are the plan\'s **Critic** for the run "Critique of the evidence"' in role
    assert "This run works without `execute_code`, `read_document`" in role
    assert f"`{run_job.skills.chosen}`" in role
    assert '- "Mechanisms" (Literature scout)' in role


async def test_a_run_keeps_the_role_it_was_launched_with_after_a_release(
    job_dir: Path, run_skills: Skills
) -> None:
    launched = _brief(run_skills.chosen).model_copy(
        update={"agent_name": "Referee", "instructions": "Grade each claim from A to F."}
    )
    await _job(job_dir, launched)
    runtime = await _load_runtime_context(job_dir)

    role = runtime["description"].split("\n\n", 1)[1]
    assert 'You are the plan\'s **Referee** for the run "Critique of the evidence"' in role
    assert "How to work in this role:\nGrade each claim from A to F." in role
    assert AGENT_PROFILES["critic"].instructions.splitlines()[0] not in role


async def test_a_run_reads_its_chosen_skills_and_goes_without_the_tools_it_left_out(
    run_job: RunJob,
) -> None:
    _runtime, executor = await _prepared(run_job.job_dir)

    disabled = executor.config.tool_server_env["OPENSCIENTIST_DISABLED_TOOLS"]
    assert set(disabled.split(",")) == SELECTABLE_TOOLS - {"search_pubmed"}
    assert executor.config.skill_keys == frozenset({run_job.skills.chosen})
    written = _written_skills(run_job.job_dir)
    assert {run_job.skills.workflow, run_job.skills.chosen} <= written
    assert run_job.skills.other not in written
    # Every other skill written is a workflow skill the deployment already had.
    assert all(
        key.startswith(f"{WORKFLOW_CATEGORY}--") for key in written - {run_job.skills.chosen}
    )
    assert (run_job.job_dir / ".claude" / "CLAUDE.md").is_file()


async def test_a_job_without_a_plan_reads_every_skill_and_keeps_every_tool(
    job_dir: Path, run_skills: Skills
) -> None:
    await _job(job_dir, None)
    runtime, executor = await _prepared(job_dir)

    assert runtime["brief"] is None
    assert runtime["description"] == "Focus on germ-free mouse studies."
    assert "OPENSCIENTIST_DISABLED_TOOLS" not in executor.config.tool_server_env
    assert executor.config.skill_keys is None
    assert {run_skills.workflow, run_skills.chosen, run_skills.other} <= _written_skills(job_dir)


async def test_a_brief_that_no_longer_reads_runs_the_job_as_a_plain_one(
    job_dir: Path, run_skills: Skills
) -> None:
    async with async_session_local() as session:
        session.add(
            Job(
                id=UUID(job_dir.name),
                research_question="Which claims about gut microbes and anxiety hold up?",
                status="running",
                brief={"run_key": "critique"},
            )
        )
        await session.commit()
    runtime, executor = await _prepared(job_dir)

    assert runtime["brief"] is None
    assert executor.config.skill_keys is None
    assert run_skills.other in _written_skills(job_dir)


@pytest.mark.parametrize(
    ("kind", "regenerable"), [(JobKind.PLAN, False), (JobKind.DISCOVERY, True)]
)
async def test_only_a_discovery_job_offers_to_write_its_report_again(
    db_session: AsyncSession, kind: JobKind, regenerable: bool
) -> None:
    job = Job(
        research_question="How do gut microbes change anxiety-like behaviour?",
        kind=kind.value,
        status=JobStatus.COMPLETED.value,
    )
    db_session.add(job)
    await db_session.flush()
    await db_session.refresh(job)

    assert JobInfo.from_db_model(job).report_regenerable is regenerable
