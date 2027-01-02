"""Stop and write report, and Cancel, against the real job manager and a
discovery loop running on a real database."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from openscientist.agent.base import IterationResult, TurnOutcome
from openscientist.database.models import Job
from openscientist.database.retry import DatabaseUnavailableError
from openscientist.job.types import STOPPED_BY_USER
from openscientist.job_manager import JobManager
from openscientist.knowledge_state import KnowledgeState
from openscientist.orchestrator import discovery
from openscientist.orchestrator.discovery import regenerate_report_async, run_discovery_async
from tests.discovery.conftest import MODEL, DiscoveryRun, committed

_REPORT_OPENINGS = ("All iterations are complete.", "The investigation ended before")


@dataclass
class _Agent:
    """A fake agent whose iteration ``hold`` and report turn wait for the test
    to release them, and whose report turns write the report file."""

    job_dir: Path
    hold: int | None = None
    hold_report: bool = False
    iteration_prompts: list[str] = field(default_factory=list)
    report_turns: list[tuple[str, bool]] = field(default_factory=list)
    on_cut: str = "end"
    held: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    cut: asyncio.Event = field(default_factory=asyncio.Event)

    async def run_iteration(self, prompt: str, reset_session: bool = False) -> IterationResult:
        if prompt.startswith(_REPORT_OPENINGS):
            self.report_turns.append((prompt, reset_session))
            if self.hold_report:
                await self._wait_for_release()
            (self.job_dir / "final_report.md").write_text("# Report\n")
        elif not self.report_turns and not prompt.startswith("Before the investigation starts"):
            self.iteration_prompts.append(prompt)
            if len(self.iteration_prompts) == self.hold:
                await self._wait_for_release()
        return IterationResult(
            outcome=TurnOutcome.COMPLETED, output="done", tool_calls=1, transcript=[]
        )

    async def _wait_for_release(self) -> None:
        self.held.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cut.set()
            if self.on_cut == "crash":
                raise RuntimeError("the harness crashed as it was cut") from None
            if self.on_cut == "hang":
                await self.release.wait()
                return
            raise


@dataclass
class _SelfStoppingAgent(_Agent):
    """A fake agent whose first iteration asks for the stop just before it returns."""

    manager: JobManager | None = None
    job_id: str = ""

    async def run_iteration(self, prompt: str, reset_session: bool = False) -> IterationResult:
        result = await super().run_iteration(prompt, reset_session)
        if self.manager is not None and self.iteration_prompts and not self.report_turns:
            await self.manager.finish_early(self.job_id, STOPPED_BY_USER)
            self.manager = None
        return result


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
    executor.run_iteration = AsyncMock(side_effect=agent.run_iteration)
    return executor


@pytest.fixture
def manager(tmp_path: Path) -> Iterator[JobManager]:
    """The real job manager, its queue pick held so no other test's job launches."""
    with patch("openscientist.job_manager.list_jobs", new_callable=AsyncMock, return_value=[]):
        job_manager = JobManager(jobs_dir=tmp_path / "jobs")
    with patch.object(job_manager, "_start_next_queued_job"):
        yield job_manager


@pytest.fixture(autouse=True)
def quick_stop_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery, "_STOP_POLL_SECONDS", 0.05)


@pytest.fixture(autouse=True)
def no_report_html() -> Iterator[None]:
    with patch("openscientist.orchestrator.report._write_report_html", new=AsyncMock()):
        yield


async def _configure(run: DiscoveryRun, *, max_iterations: int, mode: str = "autonomous") -> None:
    async with run.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE jobs SET max_iterations = :max, investigation_mode = :mode WHERE id = :job"
            ),
            {"max": max_iterations, "mode": mode, "job": run.job_id},
        )


def _start(run: DiscoveryRun, agent: _Agent) -> asyncio.Task[dict[str, str]]:
    """The discovery loop of ``run`` in a task, with ``agent`` as its harness."""

    async def go() -> dict[str, str]:
        with (
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=_executor(agent),
            ),
            patch(
                "openscientist.orchestrator.discovery._sync_version_metadata",
                new_callable=AsyncMock,
            ),
            patch("openscientist.orchestrator.discovery._append_iteration_artifacts"),
        ):
            return await run_discovery_async(run.job_dir)

    return asyncio.create_task(go())


async def _regenerate(run: DiscoveryRun, agent: _Agent) -> dict[str, str]:
    """The report-only run of ``run``, its job already writing its report."""
    async with run.engine.begin() as conn:
        await conn.execute(
            text("UPDATE jobs SET status = 'generating_report' WHERE id = :job"),
            {"job": run.job_id},
        )
    with (
        patch(
            "openscientist.orchestrator.discovery._build_agent_executor",
            return_value=_executor(agent),
        ),
        patch(
            "openscientist.orchestrator.discovery._sync_version_metadata",
            new_callable=AsyncMock,
        ),
    ):
        return await regenerate_report_async(run.job_dir)


async def _row(run: DiscoveryRun) -> Job:
    async with committed(run.engine) as session:
        return (await session.execute(select(Job).where(Job.id == UUID(run.job_id)))).scalar_one()


async def _wait_for_status(run: DiscoveryRun, status: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (await _row(run)).status == status:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"the job never reached {status}")


async def _iteration_counter(run: DiscoveryRun) -> int:
    return int((await KnowledgeState.load_from_database(run.job_id)).data["iteration"])


class TestStopAndWriteReport:
    """The owner's stop in each state the job can be in."""

    async def test_a_stop_mid_iteration_cuts_it_and_completes_with_a_report(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        await _configure(run, max_iterations=3)
        agent = _Agent(run.job_dir, hold=2)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)

        await manager.finish_early(run.job_id, STOPPED_BY_USER)
        result = await asyncio.wait_for(task, timeout=30.0)

        assert result["status"] == "completed"
        assert agent.cut.is_set()
        assert len(agent.iteration_prompts) == 2
        row = await _row(run)
        assert row.status == "completed"
        assert row.stop_note == (
            "Stopped by the user after iteration 1 of 3, interrupting iteration 2."
        )
        assert (run.job_dir / "final_report.md").is_file()
        [(report_prompt, fresh)] = agent.report_turns
        assert report_prompt.startswith("The investigation ended before")
        assert fresh is True
        assert await _iteration_counter(run) == 1

    async def test_a_stop_while_awaiting_feedback_skips_the_rest_and_reports(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        await _configure(run, max_iterations=3, mode="coinvestigate")
        agent = _Agent(run.job_dir)
        task = _start(run, agent)
        await _wait_for_status(run, "awaiting_feedback")

        await manager.finish_early(run.job_id, STOPPED_BY_USER)
        result = await asyncio.wait_for(task, timeout=30.0)

        assert result["status"] == "completed"
        assert len(agent.iteration_prompts) == 1
        row = await _row(run)
        assert row.status == "completed"
        assert row.stop_note == "Stopped by the user after iteration 1 of 3."
        assert (run.job_dir / "final_report.md").is_file()
        [(report_prompt, fresh)] = agent.report_turns
        assert report_prompt.startswith("The investigation ended before")
        assert fresh is False
        assert await _iteration_counter(run) == 1

    async def test_a_stop_during_report_generation_is_refused_and_changes_nothing(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        agent = _Agent(run.job_dir, hold_report=True)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)
        assert (await _row(run)).status == "generating_report"

        with pytest.raises(ValueError, match="This job is already writing its report."):
            await manager.finish_early(run.job_id, STOPPED_BY_USER)
        assert (await _row(run)).stop_request is None

        agent.release.set()
        result = await asyncio.wait_for(task, timeout=30.0)
        assert result["status"] == "completed"
        assert not agent.cut.is_set()
        row = await _row(run)
        assert row.stop_note is None
        [(report_prompt, _)] = agent.report_turns
        assert report_prompt.startswith("All iterations are complete.")

    async def test_a_second_stop_is_refused_while_the_first_is_pending(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        await manager.finish_early(run.job_id, STOPPED_BY_USER)
        with pytest.raises(ValueError, match="already stopping to write its report"):
            await manager.finish_early(run.job_id, STOPPED_BY_USER)

    async def test_a_stop_during_the_first_iteration_reports_that_none_completed(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        await _configure(run, max_iterations=3)
        agent = _Agent(run.job_dir, hold=1)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)

        await manager.finish_early(run.job_id, STOPPED_BY_USER)
        result = await asyncio.wait_for(task, timeout=30.0)

        assert result["status"] == "completed"
        assert agent.cut.is_set()
        row = await _row(run)
        assert row.stop_note == "Stopped by the user before any of its 3 iterations completed."
        assert (run.job_dir / "final_report.md").is_file()

    async def test_a_stop_that_lands_as_an_iteration_ends_skips_the_rest(
        self, run: DiscoveryRun, manager: JobManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The in-turn watch never polls, so only the check after the iteration sees the stop.
        monkeypatch.setattr(discovery, "_STOP_POLL_SECONDS", 3600.0)
        await _configure(run, max_iterations=3)
        agent = _SelfStoppingAgent(run.job_dir, manager=manager, job_id=run.job_id)
        result = await asyncio.wait_for(_start(run, agent), timeout=30.0)

        assert result["status"] == "completed"
        assert not agent.cut.is_set()
        assert len(agent.iteration_prompts) == 1
        row = await _row(run)
        assert row.stop_note == "Stopped by the user after iteration 1 of 3."
        [(report_prompt, _)] = agent.report_turns
        assert report_prompt.startswith("The investigation ended before")

    @pytest.mark.parametrize("on_cut", ["hang", "crash"])
    async def test_a_harness_that_misbehaves_when_cut_still_gets_its_report(
        self,
        run: DiscoveryRun,
        manager: JobManager,
        monkeypatch: pytest.MonkeyPatch,
        on_cut: str,
    ) -> None:
        monkeypatch.setattr(discovery, "_INTERRUPT_GRACE_SECONDS", 0.2)
        await _configure(run, max_iterations=3)
        agent = _Agent(run.job_dir, hold=2, on_cut=on_cut)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)

        await manager.finish_early(run.job_id, STOPPED_BY_USER)
        try:
            result = await asyncio.wait_for(task, timeout=30.0)
        finally:
            agent.release.set()

        assert result["status"] == "completed"
        row = await _row(run)
        assert row.stop_note == (
            "Stopped by the user after iteration 1 of 3, interrupting iteration 2."
        )
        assert (run.job_dir / "final_report.md").is_file()

    async def test_cancelling_the_loop_mid_turn_cuts_the_harness_turn(
        self, run: DiscoveryRun
    ) -> None:
        await _configure(run, max_iterations=3)
        agent = _Agent(run.job_dir, hold=1)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=15.0)

        await asyncio.wait_for(agent.cut.wait(), timeout=5.0)
        assert agent.report_turns == []

    @pytest.mark.parametrize(
        ("status", "refusal"),
        [
            ("pending", "This job has not started, so it has no findings to report yet."),
            ("queued", "This job has not started, so it has no findings to report yet."),
            ("completed", "This job has already ended."),
            ("failed", "This job has already ended."),
            ("cancelled", "This job has already ended."),
        ],
    )
    async def test_a_stop_is_refused_for_a_job_that_is_not_iterating(
        self, run: DiscoveryRun, manager: JobManager, status: str, refusal: str
    ) -> None:
        async with run.engine.begin() as conn:
            await conn.execute(
                text("UPDATE jobs SET status = :status WHERE id = :job"),
                {"status": status, "job": run.job_id},
            )

        with pytest.raises(ValueError, match=refusal):
            await manager.finish_early(run.job_id, STOPPED_BY_USER)
        assert (await _row(run)).stop_request is None

    async def test_a_stop_for_a_missing_job_is_refused(self, manager: JobManager) -> None:
        job_id = str(uuid4())
        with pytest.raises(ValueError, match=f"Job {job_id} not found"):
            await manager.finish_early(job_id, STOPPED_BY_USER)

    async def test_a_stop_poll_that_cannot_reach_the_database_leaves_the_turn_running(
        self, run: DiscoveryRun
    ) -> None:
        await _configure(run, max_iterations=1)
        agent = _Agent(run.job_dir, hold=1)
        polled = discovery.get_stop_request
        outage = asyncio.Event()
        missed = asyncio.Event()

        async def poll(job_id: str) -> str | None:
            if outage.is_set():
                missed.set()
                raise DatabaseUnavailableError("the database is unreachable")
            return await polled(job_id)

        with patch.object(discovery, "get_stop_request", poll):
            task = _start(run, agent)
            await asyncio.wait_for(agent.held.wait(), timeout=15.0)
            outage.set()
            await asyncio.wait_for(missed.wait(), timeout=15.0)
            outage.clear()
            agent.release.set()
            result = await asyncio.wait_for(task, timeout=30.0)

        assert result["status"] == "completed"
        assert not agent.cut.is_set()
        assert (await _row(run)).stop_note is None

    async def test_a_regenerated_report_of_a_stopped_job_says_it_ended_early(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        await _configure(run, max_iterations=3)
        agent = _Agent(run.job_dir, hold=2)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)
        await manager.finish_early(run.job_id, STOPPED_BY_USER)
        await asyncio.wait_for(task, timeout=30.0)

        regenerated = _Agent(run.job_dir)
        result = await _regenerate(run, regenerated)

        assert result["status"] == "completed"
        [(report_prompt, _fresh)] = regenerated.report_turns
        assert report_prompt.startswith("The investigation ended before")


class TestCancel:
    async def test_a_cancel_mid_iteration_ends_the_job_without_a_report(
        self, run: DiscoveryRun, manager: JobManager
    ) -> None:
        await _configure(run, max_iterations=3)
        agent = _Agent(run.job_dir, hold=2)
        task = _start(run, agent)
        await asyncio.wait_for(agent.held.wait(), timeout=15.0)

        await manager.cancel_job(run.job_id)
        # The container stop ends the turn in production. Here the turn returns.
        agent.release.set()
        result = await asyncio.wait_for(task, timeout=30.0)

        assert result["status"] == "cancelled"
        assert agent.report_turns == []
        assert not (run.job_dir / "final_report.md").exists()
        row = await _row(run)
        assert row.status == "cancelled"
        assert row.stop_note is None
        assert row.stop_request is None
