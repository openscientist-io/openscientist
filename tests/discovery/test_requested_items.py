"""The turn before iteration 1 records what the question asks for, through the
container's login, and the report opens with it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from openscientist.agent.base import IterationResult, TurnOutcome
from openscientist.knowledge_state import KnowledgeState
from openscientist.orchestrator.discovery import run_discovery_async
from openscientist.requested_items import RequestedItem
from openscientist_tools.job_meta import record_requested_items
from openscientist_tools.state import STATE
from tests.discovery.conftest import MODEL, DiscoveryRun

_QUESTION = "Pick a disease from MONDO, draw its hg38 segment and say where it sits in the nucleus."
_ASKED = (
    RequestedItem(kind="deliverable", label="a disease picked from MONDO"),
    RequestedItem(kind="deliverable", label="its hg38 segment drawn"),
    RequestedItem(kind="deliverable", label="where the segment sits in the nucleus"),
)


@dataclass
class _Agent:
    """A fake agent whose request turn records ``asks``, when given, through
    the real tool, and whose report turn writes the report file."""

    job_dir: Path
    asks: tuple[RequestedItem, ...] | None
    turns: list[tuple[str, bool]] = field(default_factory=list)

    async def run_iteration(self, prompt: str, reset_session: bool = False) -> IterationResult:
        self.turns.append((prompt, reset_session))
        if prompt.startswith("Before the investigation starts") and self.asks is not None:
            await record_requested_items(list(self.asks))
        elif prompt.startswith("All iterations are complete."):
            (self.job_dir / "final_report.md").write_text("# Report\n")
        return IterationResult(
            outcome=TurnOutcome.COMPLETED, output="done", tool_calls=1, transcript=[]
        )

    def report_prompt(self) -> str:
        [prompt] = [p for p, _ in self.turns if p.startswith("All iterations are complete.")]
        return prompt


def _executor(agent: _Agent) -> MagicMock:
    executor = MagicMock()
    executor.shutdown = AsyncMock()
    executor.prepare_job_workspace = AsyncMock()
    executor.warm_model_profile = AsyncMock()
    executor.prompt_fragments = lambda: SimpleNamespace(mcp_tool_prefix="")
    executor.provider = SimpleNamespace(
        display_name="Anthropic", effective_model_name=lambda: MODEL
    )
    executor.config = SimpleNamespace(model_override=None)
    executor.model_profile = SimpleNamespace(context_window_tokens=131_072)
    executor.file_write_tool = "Write"
    executor.skills_subdir = None
    executor.run_iteration = AsyncMock(side_effect=agent.run_iteration)
    return executor


@pytest.fixture(autouse=True)
def no_report_html() -> Iterator[None]:
    with patch("openscientist.orchestrator.report._write_report_html", new=AsyncMock()):
        yield


async def _discover(
    run: DiscoveryRun, asks: tuple[RequestedItem, ...] | None, monkeypatch: pytest.MonkeyPatch
) -> _Agent:
    async with run.engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET max_iterations = 1, research_question = :q WHERE id = :job"),
            {"q": _QUESTION, "job": run.job_id},
        )
    monkeypatch.setattr(STATE, "job_id", run.job_id)
    agent = _Agent(run.job_dir, asks)
    with (
        patch(
            "openscientist.orchestrator.discovery._build_agent_executor",
            return_value=_executor(agent),
        ),
        patch(
            "openscientist.orchestrator.discovery._sync_version_metadata", new_callable=AsyncMock
        ),
        patch("openscientist.orchestrator.discovery._append_iteration_artifacts"),
    ):
        result = await run_discovery_async(run.job_dir)
    assert result["status"] == "completed"
    return agent


async def test_the_request_turn_runs_first_and_the_report_opens_with_what_it_recorded(
    run: DiscoveryRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await _discover(run, _ASKED, monkeypatch)

    request_prompt, fresh = agent.turns[0]
    assert request_prompt.startswith("Before the investigation starts")
    assert _QUESTION in request_prompt
    assert fresh is True
    report = agent.report_prompt()
    positions = [report.index(item.label) for item in _ASKED]
    assert positions == sorted(positions)
    assert "**Summary**" not in report


async def test_a_request_turn_that_records_nothing_leaves_the_report_as_a_test(
    run: DiscoveryRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await _discover(run, None, monkeypatch)

    assert agent.turns[0][0].startswith("Before the investigation starts")
    assert (await KnowledgeState.load_from_database(run.job_id)).requested_items() == ()
    assert "**Summary**" in agent.report_prompt()
