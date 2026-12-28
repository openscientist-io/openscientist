"""A plan job run end to end on each harness: the real Claude Code, Codex and omp
CLIs, the spawned tools server and the database, with the model's replies
scripted by a fake Messages API or a fake OpenAI API."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from openscientist.agent.base import AbstractAgent
from openscientist.agent.claude_code_agent import ClaudeCodeAgent
from openscientist.agent.codex_agent import CodexAgent
from openscientist.agent.omp_agent import OmpAgent
from openscientist.database import async_session_local
from openscientist.database.models import Job, ResearchPlan
from openscientist.knowledge_state import KnowledgeState
from openscientist.orchestrator.discovery import run_discovery_async
from openscientist.orchestrator.planning import PLAN_TRANSCRIPT_FILE
from openscientist.osai.plan import PlanSpec
from openscientist.settings import clear_settings_cache
from tests.agent import fake_anthropic_api, fake_openai_api
from tests.agent.fake_anthropic_api import CallTool, Say
from tests.agent.test_chat_context_budget import isolated_cli  # noqa: F401
from tests.osai.plans import catalog, run


@pytest.fixture
def settings_rebuilt() -> Generator[None, None, None]:
    """None of the test's settings left cached after it: set up before
    monkeypatch, so torn down after its undo."""
    yield
    clear_settings_cache()


# The CLI runs with a home of its own and a fake key, against the fake API.
pytestmark = pytest.mark.usefixtures("settings_rebuilt", "isolated_cli")

_GOAL = "How do gut microbes change anxiety-like behaviour in adult mice?"


def _plan_arguments(*runs: dict[str, object]) -> dict[str, object]:
    return {
        "title": "Gut microbes and anxiety",
        "research_question": _GOAL,
        "summary": "Two literature scouts, then a synthesis.",
        "runs": list(runs),
        "background": "Germ-free mice show less anxiety-like behaviour (PMID 21282636).",
        "references": [{"pmid": "21282636", "title": "Germ-free mice", "note": "Behaviour"}],
    }


def _tool_results(body: dict[str, object]) -> list[str]:
    """The text of every tool result the request carries, oldest first."""
    texts = []
    messages = body.get("messages")
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            inner = block.get("content")
            if isinstance(inner, str):
                texts.append(inner)
            elif isinstance(inner, list):
                texts.append("".join(str(part.get("text", "")) for part in inner))
    return texts


_PLAN_TOOL = "submit_research_plan"
_PLANNER_SYSTEM = "You are OSAI, the research planner of OpenScientist."
_PLANNING_TASK = "Plan the research for this goal:"


def _anthropic_tool_names(body: dict[str, object]) -> list[str]:
    tools = body.get("tools")
    return (
        [str(tool["name"]) for tool in tools if isinstance(tool, dict)]
        if isinstance(tools, list)
        else []
    )


@dataclass(frozen=True)
class Harness:
    """One way to run the planner: the provider that selects the harness, the fake
    API its CLI is pointed at, and how to read the requests the CLI sends."""

    name: str
    provider: str
    agent: type[AbstractAgent[Any]]
    serve: Callable[[Any], AbstractContextManager[tuple[str, Any]]]
    environ: Callable[[str], dict[str, str]]
    tool_names: Callable[[dict[str, object]], list[str]]
    tool_results: Callable[[dict[str, object]], list[str]]

    def plan_tool(self, body: dict[str, object]) -> str:
        """The name this harness gives the tool, as the request offers it."""
        return next(
            (name for name in self.tool_names(body) if name.endswith(_PLAN_TOOL)), _PLAN_TOOL
        )


_HARNESSES = {
    "claude_code": Harness(
        name="claude_code",
        provider="anthropic",
        agent=ClaudeCodeAgent,
        serve=fake_anthropic_api.serving,
        environ=lambda url: {"ANTHROPIC_BASE_URL": url},
        tool_names=_anthropic_tool_names,
        tool_results=_tool_results,
    ),
    "codex": Harness(
        name="codex",
        provider="openai",
        agent=CodexAgent,
        serve=fake_openai_api.serving,
        environ=lambda url: {
            "OPENAI_API_KEY": "sk-fake",
            "CODEX_API_KEY": "sk-fake",
            "OPENSCIENTIST_LLM_PROXY_URL": url,
            "OPENSCIENTIST_MODEL": fake_openai_api.MODEL_ID,
        },
        tool_names=fake_openai_api.tool_names,
        tool_results=fake_openai_api.tool_results,
    ),
    "omp": Harness(
        name="omp",
        provider="vllm",
        agent=OmpAgent,
        serve=fake_openai_api.serving,
        environ=lambda url: {
            "VLLM_BASE_URL": url,
            "OPENSCIENTIST_MODEL": fake_openai_api.MODEL_ID,
        },
        tool_names=fake_openai_api.tool_names,
        tool_results=fake_openai_api.tool_results,
    ),
}


@pytest.fixture(
    params=[
        "claude_code",
        "codex",
        pytest.param("omp", marks=pytest.mark.requires_omp),
    ]
)
def harness(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Harness:
    """The planner's harness. omp is a binary of its own, found as the conftest
    finds it, through ``OPENSCIENTIST_TEST_OMP_BIN`` or ``PATH``."""
    chosen = _HARNESSES[request.param]
    if chosen.name == "omp":
        binary = os.environ.get("OPENSCIENTIST_TEST_OMP_BIN") or "omp"
        monkeypatch.setenv("OPENSCIENTIST_OMP_BIN", shutil.which(binary) or binary)
    return chosen


@pytest.fixture
async def plan_job(
    tmp_path: Path, test_database_url: str, _apply_migrations_once: None
) -> AsyncGenerator[Path, None]:
    job_id = uuid4()
    async with async_session_local() as session:
        session.add(
            Job(
                id=job_id,
                kind="plan",
                research_question=_GOAL,
                status="running",
            )
        )
        await session.flush()
        session.add(ResearchPlan(job_id=job_id, catalog=catalog().model_dump(mode="json")))
        await session.commit()
    await KnowledgeState(str(job_id), _GOAL, 1).save_to_database(str(job_id))
    job_dir = tmp_path / str(job_id)
    job_dir.mkdir()
    yield job_dir
    async with async_session_local() as session:
        await session.execute(delete(Job).where(Job.id == job_id))
        await session.commit()


async def _stored(job_dir: Path) -> tuple[Job, ResearchPlan]:
    async with async_session_local() as session:
        job = await session.get(Job, UUID(job_dir.name))
        row = (
            await session.execute(
                select(ResearchPlan).where(ResearchPlan.job_id == UUID(job_dir.name))
            )
        ).scalar_one()
        assert job is not None
        return job, row


async def _plan(
    job_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    reply: Callable[[dict[str, object]], object],
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Run the plan job on ``harness``, whose provider reads the fake key and URL
    from settings built after the test set them."""
    with harness.serve(reply) as (url, api):
        monkeypatch.setenv("OPENSCIENTIST_PROVIDER", harness.provider)
        for name, value in harness.environ(url).items():
            monkeypatch.setenv(name, value)
        clear_settings_cache()
        try:
            async with asyncio.timeout(180):
                result = await run_discovery_async(job_dir)
        finally:
            clear_settings_cache()
    return result, api.requests


async def test_osai_hands_in_a_plan_after_fixing_what_the_tool_refused(
    plan_job: Path, monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    def reply(body: dict[str, object]) -> CallTool | Say:
        results = harness.tool_results(body)
        tool = harness.plan_tool(body)
        if not results:
            return CallTool(tool, _plan_arguments(run("lit-a", agent="no-such-agent")))
        if len(results) == 1:
            return CallTool(tool, _plan_arguments(run("lit-a"), run("lit-b")))
        return Say("The plan is submitted.")

    result, requests = await _plan(plan_job, monkeypatch, harness, reply)

    assert result["status"] == "completed", result
    first = requests[0]
    # The planner gets its own system prompt and task, and the tool, under the
    # name the harness gives it and the prompt mentions.
    sent = json.dumps(first)
    assert _PLANNER_SYSTEM in sent
    assert _PLANNING_TASK in sent
    name = harness.plan_tool(first)
    assert name.endswith(_PLAN_TOOL) and name in harness.tool_names(first)
    # The task names the tool as the harness does.
    prefix = harness.agent.prompt_fragments().mcp_tool_prefix
    assert name.endswith(f"{prefix}{_PLAN_TOOL}")
    assert f"`{prefix}{_PLAN_TOOL}`" in sent
    refused, accepted = harness.tool_results(requests[-1])
    assert "not accepted" in refused and "no-such-agent" in refused
    assert "✅ Research plan submitted" in accepted

    job, row = await _stored(plan_job)
    assert job.status == "completed"
    assert job.short_title == "Gut microbes and anxiety"
    proposed = PlanSpec.model_validate(row.proposed)
    assert [r.key for r in proposed.runs] == ["lit-a", "lit-b"]
    assert row.edited is None
    # The planner gets no job notes and no skills of its own.
    assert not (plan_job / ".claude" / "CLAUDE.md").exists()
    assert harness.agent.skills_subdir is not None
    assert not (plan_job / harness.agent.skills_subdir).exists()
    assert (plan_job / "provenance" / PLAN_TRANSCRIPT_FILE).is_file()


async def test_a_planner_that_never_submits_fails_the_job(
    plan_job: Path, monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    result, requests = await _plan(
        plan_job, monkeypatch, harness, lambda _body: Say("Here is my plan, in prose.")
    )

    assert result["status"] == "failed"
    job, row = await _stored(plan_job)
    assert job.status == "failed"
    assert job.error_message == "OSAI did not submit a research plan."
    assert row.proposed is None
    # Asked once, then reminded on each of the two attempts left.
    assert len(requests) == 3
    assert "submit_research_plan" in json.dumps(requests[-1])
