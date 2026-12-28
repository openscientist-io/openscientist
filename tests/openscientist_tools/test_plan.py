"""The plan tool and the optional tools a run goes without, through the spawned server."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import TextContent
from sqlalchemy import delete, select

from openscientist.database import async_session_local
from openscientist.database.models import AnalysisLog, Job, ResearchPlan
from openscientist.knowledge_state import KnowledgeState
from openscientist.osai.plan import PlanSpec
from tests.osai.plans import catalog, plan, run

ServerEnv = Callable[..., dict[str, str]]
ServerParams = Callable[[dict[str, str]], StdioServerParameters]


async def _tool_names(params: StdioServerParameters) -> set[str]:
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return {tool.name for tool in (await session.list_tools()).tools}


async def test_only_a_plan_job_has_the_plan_tool(
    tmp_path: Path, server_env: ServerEnv, server_params: ServerParams
) -> None:
    assert "submit_research_plan" not in await _tool_names(server_params(server_env(tmp_path)))
    planning = server_env(tmp_path, OPENSCIENTIST_PLAN_MODE="1")
    assert "submit_research_plan" in await _tool_names(server_params(planning))


async def test_a_run_goes_without_the_tools_its_plan_withheld(
    tmp_path: Path, server_env: ServerEnv, server_params: ServerParams
) -> None:
    every = await _tool_names(server_params(server_env(tmp_path)))
    assert {"search_pubmed", "read_document", "execute_code"} <= every
    env = server_env(
        tmp_path,
        OPENSCIENTIST_DISABLED_TOOLS="search_pubmed, read_document,run_phenix_tool,set_status",
    )
    fewer = await _tool_names(server_params(env))
    assert "search_pubmed" not in fewer and "read_document" not in fewer
    # A record-keeping tool is never withheld, whatever the variable says.
    assert {"execute_code", "set_status", "update_knowledge_state"} <= fewer


@asynccontextmanager
async def _plan_job(
    server_env: ServerEnv,
    server_params: ServerParams,
    tmp_path: Path,
    test_database_url: str,
) -> AsyncGenerator[tuple[UUID, ClientSession], None]:
    job_id = uuid4()
    async with async_session_local() as setup:
        setup.add(
            Job(
                id=job_id,
                kind="plan",
                research_question="Gut microbes?",
                status="running",
            )
        )
        await setup.flush()
        setup.add(ResearchPlan(job_id=job_id, catalog=catalog().model_dump(mode="json")))
        await setup.commit()
    await KnowledgeState(str(job_id), "Gut microbes?", 1).save_to_database(str(job_id))
    try:
        env = server_env(tmp_path, OPENSCIENTIST_JOB_ID=str(job_id), OPENSCIENTIST_PLAN_MODE="1")
        env["DATABASE_URL"] = test_database_url
        env["OPENSCIENTIST_SECRET_KEY"] = os.environ["OPENSCIENTIST_SECRET_KEY"]
        async with stdio_client(server_params(env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield job_id, session
    finally:
        async with async_session_local() as cleanup:
            await cleanup.execute(delete(Job).where(Job.id == job_id))
            await cleanup.commit()


def _text(result: object) -> str:
    (block,) = result.content  # type: ignore[attr-defined]
    assert isinstance(block, TextContent)
    return block.text


async def _stored(job_id: UUID) -> ResearchPlan:
    async with async_session_local() as session:
        return (
            await session.execute(select(ResearchPlan).where(ResearchPlan.job_id == job_id))
        ).scalar_one()


async def test_a_plan_with_problems_is_sent_back_and_not_stored(
    tmp_path: Path,
    server_env: ServerEnv,
    server_params: ServerParams,
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    async with _plan_job(server_env, server_params, tmp_path, test_database_url) as (job_id, mcp):
        answer = _text(
            await mcp.call_tool(
                "submit_research_plan",
                {
                    "title": "Gut microbes and anxiety",
                    "research_question": "How do gut microbes change anxiety in mice?",
                    "summary": "One scout.",
                    "runs": [run("lit-a", agent="wizard"), {"key": "Bad Key"}],
                },
            )
        )
        assert answer.startswith("❌ The plan was not accepted.")
        assert "runs[1].key" in answer
        assert (await _stored(job_id)).proposed is None


async def test_an_accepted_plan_is_stored_resolved_and_logged_as_a_count(
    tmp_path: Path,
    server_env: ServerEnv,
    server_params: ServerParams,
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    proposal = plan(
        run("lit-a"),
        run("synthesis", agent="synthesizer", depends_on=["lit-a"]),
        references=[{"pmid": "PMID: 31234567", "title": "Germ-free mice"}],
    ).model_dump(mode="json", exclude_none=True)
    async with _plan_job(server_env, server_params, tmp_path, test_database_url) as (job_id, mcp):
        answer = _text(await mcp.call_tool("submit_research_plan", proposal))
        assert answer.startswith("✅ Research plan submitted: Gut microbes and anxiety (2 runs)")
        stored = PlanSpec.model_validate((await _stored(job_id)).proposed)
        assert stored.runs[0].tools == ["search_pubmed", "read_document"]
        assert stored.references[0].pmid == "31234567"
        async with async_session_local() as session:
            job = await session.get(Job, job_id)
            assert job is not None and job.short_title == "Gut microbes and anxiety"
            (entry,) = (
                await session.execute(
                    select(AnalysisLog).where(
                        AnalysisLog.job_id == job_id,
                        AnalysisLog.action_type == "submit_research_plan",
                    )
                )
            ).scalars()
        logged = json.dumps(entry.input_data)
        assert "lit-a" not in logged and "Gut microbes" not in logged
        assert entry.input_data is not None and entry.input_data.get("runs") == 2


async def test_the_plan_tool_schema_names_the_fields_of_a_run_and_a_reference(
    tmp_path: Path, server_env: ServerEnv, server_params: ServerParams
) -> None:
    env = server_env(tmp_path, OPENSCIENTIST_PLAN_MODE="1")
    async with stdio_client(server_params(env)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    schema = tools["submit_research_plan"].inputSchema
    defs = schema["$defs"]
    run_fields = {
        "key",
        "title",
        "agent",
        "research_question",
        "objective",
        "depends_on",
    }
    run_schema = next(d for d in defs.values() if run_fields <= set(d["properties"]))
    assert all(run_schema["properties"][name].get("description") for name in run_fields)
    reference_schema = next(d for d in defs.values() if {"pmid", "note"} <= set(d["properties"]))
    assert "verified" not in reference_schema["properties"]


async def test_a_run_with_a_missing_field_and_an_extra_one_gets_the_plan_problems(
    tmp_path: Path,
    server_env: ServerEnv,
    server_params: ServerParams,
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    async with _plan_job(server_env, server_params, tmp_path, test_database_url) as (job_id, mcp):
        answer = _text(
            await mcp.call_tool(
                "submit_research_plan",
                {
                    "title": "Gut microbes and anxiety",
                    "research_question": "How do gut microbes change anxiety in mice?",
                    "summary": "One scout.",
                    "runs": [{"key": "lit-a", "title": "Scout", "colour": "red"}],
                },
            )
        )
        assert "runs[0].agent" in answer and "colour" not in answer
        assert (await _stored(job_id)).proposed is None


async def _retrieve(job_id: UUID, *pmids: str) -> None:
    ks = await KnowledgeState.load_from_database(str(job_id))
    for pmid in pmids:
        ks.add_literature(pmid=pmid, title=f"Paper {pmid}", abstract="Abstract", search_query="q")
    await ks.save_to_database(str(job_id))


async def test_references_are_marked_by_whether_the_job_retrieved_them(
    tmp_path: Path,
    server_env: ServerEnv,
    server_params: ServerParams,
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    proposal = plan(run("lit-a")).model_dump(mode="json", exclude_none=True)
    proposal["references"] = [
        {"pmid": "111", "title": "Retrieved", "verified": True},
        {"pmid": "PMID: 222", "title": "Invented", "verified": True},
        {"title": "No PMID"},
    ]
    async with _plan_job(server_env, server_params, tmp_path, test_database_url) as (job_id, mcp):
        await _retrieve(job_id, "111")
        answer = _text(await mcp.call_tool("submit_research_plan", proposal))
        assert answer.startswith("✅ Research plan submitted")
        assert "222" in answer and "111" not in answer
        stored = PlanSpec.model_validate((await _stored(job_id)).proposed)
        assert [ref.verified for ref in stored.references] == [True, False, False]
