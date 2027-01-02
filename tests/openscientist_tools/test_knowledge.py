"""Tests for the standalone knowledge tools."""

from __future__ import annotations

import inspect
import os
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import TextContent
from sqlalchemy import delete

from openscientist.database import async_session_local
from openscientist.database.models.job import Job
from openscientist.knowledge_state import HYPOTHESIS_STATUSES, KnowledgeState
from openscientist.prompts import generate_job_claude_md
from openscientist_tools.knowledge import (
    add_hypothesis,
    read_knowledge_state,
    update_hypothesis,
    update_knowledge_state,
)
from openscientist_tools.state import STATE
from tests.bound_job import bound_job


@asynccontextmanager
async def _spawned_for_job(
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    tmp_path: Path,
    test_database_url: str,
    job_id: UUID,
    *,
    env_overrides: dict[str, str] | None = None,
) -> AsyncGenerator[ClientSession, None]:
    """Create a Job row, spawn the subprocess MCP server with env bound to
    that job_id (and optional ``env_overrides``), yield a connected
    `ClientSession`, then delete the Job."""
    async with async_session_local() as setup:
        setup.add(
            Job(
                id=job_id,
                research_question="knowledge subprocess test",
                llm_provider="mock",
                llm_config={"model": "mock-model-v1"},
                status="pending",
            )
        )
        await setup.commit()
    try:
        env = server_env(tmp_path, OPENSCIENTIST_JOB_ID=str(job_id))
        env["DATABASE_URL"] = test_database_url
        env["OPENSCIENTIST_SECRET_KEY"] = os.environ["OPENSCIENTIST_SECRET_KEY"]
        if env_overrides:
            env.update(env_overrides)
        async with stdio_client(server_params(env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    finally:
        async with async_session_local() as cleanup:
            await cleanup.execute(delete(Job).where(Job.id == job_id))
            await cleanup.commit()


_LONG_ABSTRACT = "Carnosine rose in the cold. " + "Detail " * 400 + "END-OF-ABSTRACT."


@asynccontextmanager
async def _seeded_job(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[UUID, None]:
    """A job holding findings over two iterations, one with a citation, a tested
    hypothesis, three papers, an iteration summary, owner feedback, a literature
    search and two runs, one failed, bound to `STATE.job_id`."""
    async with bound_job(monkeypatch) as job_id:
        ks = await KnowledgeState.load_from_database(str(job_id))
        ks.add_literature(pmid="111", title="Carnosine in cold stress", abstract=_LONG_ABSTRACT)
        ks.add_literature(pmid="222", title="Heat shock proteins", abstract="Heat.")
        ks.add_literature(pmid="333", title="Sleep after cold exposure", abstract="Sleep.")
        ks.add_finding(
            title="Carnosine rises in Cold-adapted cells",
            evidence="p=0.002, d=1.1",
            citations=[
                {"pmid": "111", "snippet": "Carnosine rose in the cold.", "explanation": "direct"}
            ],
        )
        for number in range(2, 4):
            ks.add_finding(title=f"Marker {number} unchanged", evidence=f"p=0.{number}")
        ks.data["findings"][1]["biological_interpretation"] = "Unlike cold carnosine levels"
        ks.add_hypothesis(statement="Cold induces carnosine synthesis")
        ks.update_hypothesis(
            "H001",
            {"status": "supported", "result": {"summary": "CARNS1 up", "conclusion": "holds"}},
        )
        ks.add_hypothesis(statement="Heat lowers marker 3")
        ks.log_analysis(action="search_pubmed", query="cold carnosine", description="search")
        ks.log_analysis(
            action="execute_code",
            code="print(rows)",
            output="120 rows",
            language="python",
            description="count rows",
            success=True,
            execution_time=0.5,
        )
        ks.add_iteration_summary(1, "Tested the cold markers one by one.", "Cold markers")
        ks.add_feedback("Look at heat next", after_iteration=1)
        ks.data["iteration"] = 2
        for number in range(4, 6):
            ks.add_finding(title=f"Marker {number} unchanged", evidence=f"p=0.{number}")
        ks.log_analysis(
            action="execute_code",
            code="1/0",
            output="partial",
            language="python",
            description="divide",
            success=False,
            error="ZeroDivisionError: division by zero",
            traceback="Traceback (most recent call last):\n  line 1",
        )
        await ks.save_to_database(str(job_id))
        yield job_id


def _text(result: object) -> str:
    blocks = result.content  # type: ignore[attr-defined]
    (block,) = blocks
    assert isinstance(block, TextContent)
    return block.text


@pytest.fixture(autouse=True)
def _state_job_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(STATE, "job_id", "test-job-uuid")


# ----- In-process branch coverage (mocked KS persistence) -----


async def test_update_knowledge_state_records_finding(
    patched_ks_persistence: KnowledgeState,
) -> None:
    result = await update_knowledge_state(
        title="Carnosine accumulation in cold-adapted cells",
        evidence="p<0.01, n=12",
        interpretation="suggests upregulated synthesis",
        description="primary discovery",
    )
    assert result.startswith("✅ Finding #1 recorded: Carnosine accumulation in cold-adapted cells")
    findings = patched_ks_persistence.data["findings"]
    assert len(findings) == 1
    assert findings[0]["biological_interpretation"] == "suggests upregulated synthesis"
    last_log = patched_ks_persistence.data["analysis_log"][-1]
    assert last_log["action"] == "update_knowledge_state"
    assert last_log["title"] == "Carnosine accumulation in cold-adapted cells"


async def test_update_knowledge_state_with_unchecked_citation(
    patched_ks_persistence: KnowledgeState,
) -> None:
    result = await update_knowledge_state(
        title="Finding with citation",
        evidence="p=0.02",
        citations=[
            {
                "pmid": "99999",
                "snippet": "anything",
                "explanation": "unrelated",
            }
        ],
    )
    assert "ℹ️" in result
    assert "PMID:99999" in result
    assert "paper not in literature list" in result


async def test_update_knowledge_state_with_mismatch_citation(
    patched_ks_persistence: KnowledgeState,
) -> None:
    patched_ks_persistence.add_literature(
        pmid="12345",
        title="Real paper",
        abstract="Cells adapt to cold by upregulating chaperones.",
        search_query="cold adaptation",
    )
    result = await update_knowledge_state(
        title="Finding with mismatch",
        evidence="p=0.04",
        citations=[
            {
                "pmid": "12345",
                "snippet": "totally unrelated nonsense phrase that is absent",
                "explanation": "wrong snippet",
            }
        ],
    )
    assert "⚠️" in result
    assert "PMID:12345" in result
    assert "snippet not found in abstract" in result


async def test_add_hypothesis_returns_id_and_records(
    patched_ks_persistence: KnowledgeState,
) -> None:
    result = await add_hypothesis("Cold exposure increases carnosine via X pathway")
    assert result == "✅ Hypothesis H001 added: Cold exposure increases carnosine via X pathway"
    hyps = patched_ks_persistence.data["hypotheses"]
    assert len(hyps) == 1
    assert hyps[0]["id"] == "H001"
    assert hyps[0]["statement"] == "Cold exposure increases carnosine via X pathway"


async def test_update_hypothesis_invalid_status(
    patched_ks_persistence: KnowledgeState,
) -> None:
    result = await update_hypothesis(hypothesis_id="H001", status="bogus")
    assert result.startswith("❌ Invalid status 'bogus'")
    assert "pending, testing, supported, partially_supported, rejected, inconclusive" in result


def test_job_doc_teaches_only_what_update_hypothesis_accepts() -> None:
    doc = generate_job_claude_md(use_hypotheses=True)
    entry = doc.split("**update_hypothesis**", 1)[1].split("\n**", 1)[0]
    (status_line,) = (line for line in entry.splitlines() if line.startswith("- `status`"))
    (example_call,) = (line for line in doc.splitlines() if "update_hypothesis(" in line)
    statuses = {
        *re.findall(r'`"(\w+)"`', status_line),
        *re.findall(r'status="(\w+)"', example_call),
        *re.findall(r'Update hypothesis to `"(\w+)"`', doc),
    }
    assert statuses
    assert statuses <= set(HYPOTHESIS_STATUSES)
    parameters = inspect.signature(update_hypothesis).parameters
    arguments = {
        *re.findall(r"^- `(\w+)`:", entry, flags=re.MULTILINE),
        *re.findall(r'(\w+)="', example_call),
    }
    assert arguments <= parameters.keys()


@pytest.mark.parametrize("status", ["partially_supported", "inconclusive"])
async def test_update_hypothesis_records_a_tested_outcome(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None, status: str
) -> None:
    job_id = uuid4()
    async with async_session_local() as setup:
        setup.add(
            Job(
                id=job_id,
                research_question="hypothesis outcome test",
                llm_provider="mock",
                llm_config={"model": "mock-model-v1"},
                status="pending",
            )
        )
        await setup.commit()
    try:
        seeded = await KnowledgeState.load_from_database(str(job_id))
        seeded.add_hypothesis(statement="Cold induces carnosine")
        await seeded.save_to_database(str(job_id))
        monkeypatch.setattr(STATE, "job_id", str(job_id))

        result = await update_hypothesis(
            hypothesis_id="H001", status=status, result_summary="mixed", conclusion="unclear"
        )

        assert result.endswith(f"Hypothesis H001 updated to '{status}'")
        (entry,) = (await KnowledgeState.load_from_database(str(job_id))).data["hypotheses"]
        assert entry["status"] == status
        assert entry["result"]["summary"] == "mixed"
        assert entry["result"]["conclusion"] == "unclear"
    finally:
        async with async_session_local() as cleanup:
            await cleanup.execute(delete(Job).where(Job.id == job_id))
            await cleanup.commit()


async def test_update_hypothesis_nonexistent_id_returns_error(
    patched_ks_persistence: KnowledgeState,
) -> None:
    result = await update_hypothesis(hypothesis_id="H999", status="supported")
    assert result.startswith("❌ ")


async def test_update_hypothesis_supported_includes_emoji_and_result(
    patched_ks_persistence: KnowledgeState,
) -> None:
    patched_ks_persistence.add_hypothesis(statement="Stub", proposed_by="agent")
    patched_ks_persistence.data["iteration"] = 4

    result = await update_hypothesis(
        hypothesis_id="H001",
        status="supported",
        result_summary="strong correlation",
        p_value="p=0.001",
        effect_size="r=0.7",
        conclusion="primary mechanism likely",
    )
    assert result == "✅ Hypothesis H001 updated to 'supported'"
    entry = next(h for h in patched_ks_persistence.data["hypotheses"] if h["id"] == "H001")
    assert entry["status"] == "supported"
    assert entry["tested_at_iteration"] == 4
    assert entry["result"]["summary"] == "strong correlation"
    assert entry["result"]["p_value"] == "p=0.001"


@pytest.mark.parametrize(
    "status,emoji",
    [
        ("testing", "🔬"),
        ("supported", "✅"),
        ("partially_supported", "🟡"),
        ("rejected", "❌"),
        ("inconclusive", "❔"),
    ],
)
async def test_update_hypothesis_status_emoji_map(
    patched_ks_persistence: KnowledgeState,
    status: str,
    emoji: str,
) -> None:
    patched_ks_persistence.add_hypothesis(statement="Stub", proposed_by="agent")
    result = await update_hypothesis(hypothesis_id="H001", status=status)
    assert result == f"{emoji} Hypothesis H001 updated to '{status}'"


# ----- Full-call subprocess + real-DB tests, one per tool -----


async def test_update_knowledge_state_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    """update_knowledge_state is unconditional, so this runs WITHOUT
    OPENSCIENTIST_USE_HYPOTHESES set, matching the default production env."""
    job_id = uuid4()
    async with _spawned_for_job(
        server_env,
        server_params,
        tmp_path,
        test_database_url,
        job_id,
    ) as mcp:
        response = await mcp.call_tool(
            "update_knowledge_state",
            {
                "title": "Subprocess finding",
                "evidence": "p<0.05",
                "interpretation": "real test",
                "description": "verifying subprocess",
            },
        )
        assert _text(response).startswith("✅ Finding #1 recorded: Subprocess finding")

        reloaded = await KnowledgeState.load_from_database(str(job_id))
        assert len(reloaded.data["findings"]) == 1
        assert reloaded.data["findings"][0]["title"] == "Subprocess finding"


async def test_add_hypothesis_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    async with _spawned_for_job(
        server_env,
        server_params,
        tmp_path,
        test_database_url,
        job_id,
        env_overrides={"OPENSCIENTIST_USE_HYPOTHESES": "1"},
    ) as mcp:
        response = await mcp.call_tool("add_hypothesis", {"statement": "Cold induces carnosine"})
        assert _text(response) == "✅ Hypothesis H001 added: Cold induces carnosine"

        reloaded = await KnowledgeState.load_from_database(str(job_id))
        assert len(reloaded.data["hypotheses"]) == 1
        assert reloaded.data["hypotheses"][0]["statement"] == "Cold induces carnosine"


async def test_update_hypothesis_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    async with async_session_local() as setup:
        setup.add(
            Job(
                id=job_id,
                research_question="seeded hypothesis",
                llm_provider="mock",
                llm_config={"model": "mock-model-v1"},
                status="pending",
            )
        )
        await setup.commit()
    try:
        seeded = await KnowledgeState.load_from_database(str(job_id))
        seeded.add_hypothesis(statement="Seed statement", proposed_by="agent")
        await seeded.save_to_database(str(job_id))

        env = server_env(tmp_path, OPENSCIENTIST_JOB_ID=str(job_id))
        env["DATABASE_URL"] = test_database_url
        env["OPENSCIENTIST_SECRET_KEY"] = os.environ["OPENSCIENTIST_SECRET_KEY"]
        env["OPENSCIENTIST_USE_HYPOTHESES"] = "1"

        async with stdio_client(server_params(env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                response = await session.call_tool(
                    "update_hypothesis",
                    {"hypothesis_id": "H001", "status": "supported"},
                )
                assert _text(response) == "✅ Hypothesis H001 updated to 'supported'"

        reloaded = await KnowledgeState.load_from_database(str(job_id))
        entry = next(h for h in reloaded.data["hypotheses"] if h["id"] == "H001")
        assert entry["status"] == "supported"
        assert entry["tested_at_iteration"] == seeded.data["iteration"]
    finally:
        async with async_session_local() as cleanup:
            await cleanup.execute(delete(Job).where(Job.id == job_id))
            await cleanup.commit()


async def test_read_knowledge_state_starts_with_the_first_lines_of_every_kind(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with _seeded_job(monkeypatch):
        result = await read_knowledge_state()
    for line in (
        "F001 · iteration 1 · Carnosine rises in Cold-adapted cells",
        "H001 [supported] · iteration 1 · Cold induces carnosine synthesis",
        "L001 · PMID 111 · iteration 1 · Carnosine in cold stress",
        "I1 · Cold markers",
        "O1 · after iteration 1 · Look at heat next",
        "R001 · iteration 1 · execute_code python · succeeded · count rows",
        "R002 · iteration 2 · execute_code python · failed · divide",
    ):
        assert line in result
    assert "search_pubmed" not in result
    assert "p=0.002" not in result


async def test_a_listing_gives_index_lines_a_page_at_a_time_with_the_total(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with _seeded_job(monkeypatch):
        listing = await read_knowledge_state(kind="findings")
        rest = await read_knowledge_state(kind="findings", cursor=3)
    assert "Findings 1–5 of 5" in listing
    assert "F005 · iteration 2 · Marker 5 unchanged" in listing
    assert "p=0.002" not in listing
    assert "Unlike cold" not in listing
    assert "Findings 4–5 of 5" in rest
    assert "F003" not in rest


async def test_details_come_only_for_the_ids_asked(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with _seeded_job(monkeypatch):
        result = await read_knowledge_state(ids=["F001", "f002", "L001", "H001", "I1", "O1"])
    assert "p=0.002, d=1.1" in result
    assert 'PMID 111 [verified]: "Carnosine rose in the cold."' in result
    assert "Unlike cold carnosine levels" in result
    assert _LONG_ABSTRACT in result
    assert "CARNS1 up" in result
    assert "holds" in result
    assert "Tested the cold markers one by one." in result
    assert "Look at heat next" in result
    assert "L002" not in result
    assert "F003" not in result


async def test_a_failed_run_reads_back_with_its_code_output_error_and_traceback(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with _seeded_job(monkeypatch):
        result = await read_knowledge_state(ids=["R002"])
    for part in (
        "1/0",
        "partial",
        "ZeroDivisionError: division by zero",
        "Traceback (most recent call last):\n  line 1",
    ):
        assert part in result
    assert "120 rows" not in result


async def test_a_listing_keeps_items_matching_every_filter(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with _seeded_job(monkeypatch):
        supported = await read_knowledge_state(kind="hypotheses", status="supported")
        later = await read_knowledge_state(kind="findings", iteration=2)
        cold = await read_knowledge_state(kind="literature", query="cold CARNOSINE")
        in_abstract = await read_knowledge_state(kind="literature", query="end-of-abstract")
        failed = await read_knowledge_state(kind="runs", status="failed")
        everywhere = await read_knowledge_state(query="cold carnosine")
    assert "H001" in supported
    assert "H002" not in supported
    assert re.findall(r"^F\d+", later, re.MULTILINE) == ["F004", "F005"]
    assert "L001" in cold
    assert "L003" not in cold
    assert "L001" in in_abstract
    assert "R002" in failed
    assert "R001" not in failed
    assert "F001" in everywhere
    assert "F002" in everywhere
    assert "H001" in everywhere
    assert "L001" in everywhere
    assert "F003" not in everywhere
    assert "L002" not in everywhere


async def test_read_knowledge_state_says_when_nothing_matches(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with _seeded_job(monkeypatch):
        result = await read_knowledge_state(query="ketamine")
        missing = await read_knowledge_state(ids=["F099"])
    assert result == "Nothing recorded matches these filters."
    assert "Not recorded: F099" in missing


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        ({"ids": ["F001"], "kind": "findings"}, "ids alone"),
        ({"ids": ["X1"]}, "Unknown id 'X1'"),
        ({"status": "supported"}, "status"),
        ({"kind": "findings", "status": "supported"}, "status"),
        ({"kind": "hypotheses", "status": "refuted"}, "refuted"),
        ({"cursor": 50}, "cursor"),
    ],
)
async def test_read_knowledge_state_refuses_arguments_it_cannot_apply(
    monkeypatch: pytest.MonkeyPatch,
    _apply_migrations_once: None,
    arguments: dict[str, object],
    refusal: str,
) -> None:
    async with _seeded_job(monkeypatch):
        result = await read_knowledge_state(**arguments)  # type: ignore[arg-type]
    assert result.startswith("❌")
    assert refusal in result


_ANSWER_BOUND = 50_000


async def test_answers_stay_bounded_for_a_job_of_60_findings_2000_papers_and_250_runs(
    monkeypatch: pytest.MonkeyPatch, _apply_migrations_once: None
) -> None:
    async with bound_job(monkeypatch) as job_id:
        ks = await KnowledgeState.load_from_database(str(job_id))
        for number in range(1, 2001):
            ks.add_literature(pmid=str(number), title=f"Paper {number}", abstract="a" * 2500)
        for number in range(1, 61):
            ks.add_finding(
                title=f"Finding {number}",
                evidence="e" * 500,
                citations=[{"pmid": "1", "snippet": "a" * 300, "explanation": "x" * 300}] * 5,
            )
            ks.data["findings"][-1]["biological_interpretation"] = "i" * 3000
        for number in range(1, 251):
            ks.log_analysis(
                action="execute_code",
                code="c" * 20_000,
                output="o" * 10_000,
                language="python",
                description=f"run {number}",
                success=number % 2 == 0,
                error="E" * 10_000,
                traceback="T" * 10_000,
            )
        await ks.save_to_database(str(job_id))

        answers = [await read_knowledge_state()]
        for kind in ("findings", "literature", "runs"):
            answers.append(await read_knowledge_state(kind=kind))
        answers.append(await read_knowledge_state(kind="runs", status="failed", query="ccc"))
        listed: list[str] = []
        cursor = 0
        while len(listed) < 2000:
            page = await read_knowledge_state(kind="literature", cursor=cursor)
            answers.append(page)
            lines = [line for line in page.splitlines() if re.match(r"L\d", line)]
            assert lines
            listed.extend(lines)
            cursor += len(lines)
        runs = await read_knowledge_state(ids=[f"R{number}" for number in range(1, 51)])
        answers.append(runs)
        answers.append(await read_knowledge_state(ids=[f"F{number}" for number in range(1, 51)]))

    assert max(map(len, answers)) <= _ANSWER_BOUND
    assert listed == [f"L{n:03d} · PMID {n} · iteration 1 · Paper {n}" for n in range(1, 2001)]
    assert "R001" in runs
    assert "R050" in runs.split("Not shown")[-1]


async def test_read_knowledge_state_via_subprocess(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    """Registered without OPENSCIENTIST_USE_HYPOTHESES, like the writing tool."""
    job_id = uuid4()
    async with _spawned_for_job(
        server_env,
        server_params,
        tmp_path,
        test_database_url,
        job_id,
    ) as mcp:
        await mcp.call_tool(
            "update_knowledge_state", {"title": "Subprocess finding", "evidence": "p<0.05"}
        )
        response = await mcp.call_tool("read_knowledge_state", {"query": "subprocess"})
        assert re.search(r"^F001 · iteration \d+ · Subprocess finding$", _text(response), re.M)


# ----- Conditional registration tests -----


async def test_hypothesis_tools_present_when_use_hypotheses_true(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    async with _spawned_for_job(
        server_env,
        server_params,
        tmp_path,
        test_database_url,
        job_id,
        env_overrides={"OPENSCIENTIST_USE_HYPOTHESES": "1"},
    ) as mcp:
        tools = await mcp.list_tools()
        names = {t.name for t in tools.tools}
        assert "update_knowledge_state" in names
        assert "add_hypothesis" in names
        assert "update_hypothesis" in names


async def test_hypothesis_tools_absent_when_use_hypotheses_false(
    tmp_path: Path,
    server_env: Callable[..., dict[str, str]],
    server_params: Callable[[dict[str, str]], StdioServerParameters],
    test_database_url: str,
    _apply_migrations_once: None,
) -> None:
    job_id = uuid4()
    async with _spawned_for_job(
        server_env,
        server_params,
        tmp_path,
        test_database_url,
        job_id,
        env_overrides={"OPENSCIENTIST_USE_HYPOTHESES": "0"},
    ) as mcp:
        tools = await mcp.list_tools()
        names = {t.name for t in tools.tools}
        assert "update_knowledge_state" in names
        assert "add_hypothesis" not in names
        assert "update_hypothesis" not in names
