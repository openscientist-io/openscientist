"""Tests for orchestrator helper functions.

Only tests pure/helper functions that don't spawn subprocesses or require
the full agent loop. The run_discovery_async integration is too heavyweight for
unit testing.
"""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from openscientist.agent.base import IterationResult, TurnOutcome
from openscientist.orchestrator import (
    get_version_metadata,
    increment_ks_iteration,
)
from openscientist.settings import clear_settings_cache

# The turn before iteration 1 that records what the question asks for.
_REQUEST_TURN = IterationResult(
    outcome=TurnOutcome.COMPLETED, output="recorded", tool_calls=1, transcript=[]
)

# ─── get_version_metadata ─────────────────────────────────────────────


class TestGetVersionMetadata:
    """Tests for version metadata collection."""

    @patch.dict(
        os.environ,
        {
            "OPENSCIENTIST_COMMIT": "abc123def456",
            "OPENSCIENTIST_BUILD_TIME": "2026-02-01T00:00:00",
        },
    )
    # Any earlier caller in the same worker caches the real commit.
    @patch("openscientist.version._commit", None)
    def test_from_env_vars(self):
        info = get_version_metadata()
        assert info["openscientist_commit"] == "abc123def456"
        assert info["openscientist_build_time"] == "2026-02-01T00:00:00"

    @patch.dict(os.environ, {"OPENSCIENTIST_COMMIT": "unknown"}, clear=False)
    @patch("openscientist.version._commit", None)
    @patch("subprocess.run")
    def test_falls_back_to_git(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="abcdef123456789\n")
        # Remove build time so it doesn't appear
        with patch.dict(os.environ, {"OPENSCIENTIST_BUILD_TIME": "unknown"}):
            info = get_version_metadata()
        assert info.get("openscientist_commit", "").startswith("abcdef12")

    @patch.dict(os.environ, {}, clear=True)
    @patch("subprocess.run", side_effect=FileNotFoundError)
    @patch("openscientist.orchestrator.discovery.Path")
    def test_empty_when_no_info_available(self, mock_path_cls, _mock_run):
        mock_path_cls.return_value.exists.return_value = False
        info = get_version_metadata()
        assert isinstance(info, dict)

    def test_records_sdk_versions(self, pinned_harness):
        pinned_harness("anthropic", "claude_code")
        info = get_version_metadata()
        assert info["claude_code_version"]
        assert info["claude_agent_sdk_version"]

    def test_sdk_version_break_keeps_cli_version(self, pinned_harness):
        pinned_harness("anthropic", "claude_code")
        with patch.dict(sys.modules, {"claude_agent_sdk._version": None}):
            info = get_version_metadata()
        assert info["claude_code_version"]
        assert "claude_agent_sdk_version" not in info

    def test_cli_version_break_keeps_sdk_version(self, pinned_harness):
        pinned_harness("anthropic", "claude_code")
        with patch.dict(sys.modules, {"claude_agent_sdk._cli_version": None}):
            info = get_version_metadata()
        assert info["claude_agent_sdk_version"]
        assert "claude_code_version" not in info

    def test_both_version_modules_break_fails_soft(self, pinned_harness):
        pinned_harness("anthropic", "claude_code")
        broken = {"claude_agent_sdk._cli_version": None, "claude_agent_sdk._version": None}
        with patch.dict(sys.modules, broken):
            info = get_version_metadata()
        assert "claude_code_version" not in info
        assert "claude_agent_sdk_version" not in info


@pytest.fixture
def pinned_harness(monkeypatch):
    """Pin provider + harness env and rebuild settings so factory resolution is real.

    Also pins OPENSCIENTIST_COMMIT so get_commit() never shells out, keeping the
    subprocess monkeypatches below scoped to the harness version probe.
    """

    def pin(provider: str, harness: str) -> None:
        monkeypatch.setenv("OPENSCIENTIST_PROVIDER", provider)
        monkeypatch.setenv("OPENSCIENTIST_HARNESS", harness)
        monkeypatch.setenv("OPENSCIENTIST_COMMIT", "0123456789ab")
        clear_settings_cache()

    yield pin
    clear_settings_cache()


class TestVersionMetadataHarness:
    """The resolved harness id and its version in the provenance metadata."""

    def test_claude_code_records_sdk_versions_without_probing(self, pinned_harness, monkeypatch):
        pinned_harness("anthropic", "claude_code")
        monkeypatch.setattr(
            subprocess, "run", MagicMock(side_effect=AssertionError("no CLI probe expected"))
        )
        info = get_version_metadata()
        assert info["agent_harness"] == "claude_code"
        assert info["agent_harness_version"] == info["claude_code_version"]
        assert info["claude_agent_sdk_version"]

    def test_auto_resolves_to_provider_family(self, pinned_harness):
        pinned_harness("anthropic", "auto")
        info = get_version_metadata()
        assert info["agent_harness"] == "claude_code"

    def test_omp_probes_the_binary_the_agent_runs(self, pinned_harness, monkeypatch):
        pinned_harness("anthropic", "omp")
        monkeypatch.setenv("OPENSCIENTIST_OMP_BIN", "/opt/pinned/omp")
        calls: list[list[str]] = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="omp/17.1.5\n", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        info = get_version_metadata()
        assert info["agent_harness"] == "omp"
        assert info["agent_harness_version"] == "17.1.5"
        assert "claude_code_version" not in info
        assert "claude_agent_sdk_version" not in info
        assert calls == [["/opt/pinned/omp", "--version"]]

    def test_codex_probes_the_binary_the_agent_runs(self, pinned_harness, monkeypatch):
        pinned_harness("openai", "codex")
        monkeypatch.setattr("codex_cli_bin.bundled_codex_path", lambda: Path("/opt/pinned/codex"))
        calls: list[list[str]] = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="codex-cli 0.0.0\n", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        info = get_version_metadata()
        assert info["agent_harness"] == "codex"
        assert info["agent_harness_version"] == "0.0.0"
        assert "claude_code_version" not in info
        assert "claude_agent_sdk_version" not in info
        assert calls == [["/opt/pinned/codex", "--version"]]

    def test_missing_cli_fails_soft(self, pinned_harness, monkeypatch):
        pinned_harness("anthropic", "omp")
        monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=FileNotFoundError("omp")))
        info = get_version_metadata()
        assert info["agent_harness"] == "omp"
        assert "agent_harness_version" not in info

    def test_hanging_cli_fails_soft(self, pinned_harness, monkeypatch):
        pinned_harness("openai", "codex")
        monkeypatch.setattr(
            subprocess,
            "run",
            MagicMock(side_effect=subprocess.TimeoutExpired(cmd=["codex", "--version"], timeout=3)),
        )
        info = get_version_metadata()
        assert info["agent_harness"] == "codex"
        assert "agent_harness_version" not in info

    def test_failing_cli_fails_soft(self, pinned_harness, monkeypatch):
        pinned_harness("anthropic", "omp")
        monkeypatch.setattr(
            subprocess,
            "run",
            MagicMock(side_effect=subprocess.CalledProcessError(1, ["omp", "--version"])),
        )
        info = get_version_metadata()
        assert info["agent_harness"] == "omp"
        assert "agent_harness_version" not in info

    def test_unparseable_version_records_the_raw_line(self, pinned_harness, monkeypatch):
        pinned_harness("anthropic", "omp")
        monkeypatch.setenv("OPENSCIENTIST_OMP_BIN", "/opt/pinned/omp")

        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="omp nightly build\n", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        info = get_version_metadata()
        assert info["agent_harness_version"] == "omp nightly build"

    def test_blank_version_output_records_nothing(self, pinned_harness, monkeypatch):
        pinned_harness("anthropic", "omp")

        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="\n", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        info = get_version_metadata()
        assert info["agent_harness"] == "omp"
        assert "agent_harness_version" not in info


# ─── discovery cancellation / failure flow ────────────────────────────


class TestDiscoveryCancellationAndFailure:
    """Regression tests for cancellation and iteration-failure handling."""

    @pytest.mark.asyncio
    async def test_cancelled_feedback_wait_does_not_resume_running(self, tmp_path):
        from openscientist.orchestrator.discovery import _wait_for_coinvestigate_feedback

        job_id = str(uuid4())
        job_dir = tmp_path / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        wait_outcome = {
            "outcome": "cancelled",
            "feedback_text": None,
        }

        with (
            patch(
                "openscientist.orchestrator.discovery.update_job_status", new_callable=AsyncMock
            ) as mock_update,
            patch(
                "openscientist.orchestrator.discovery.wait_for_feedback_or_timeout",
                new_callable=AsyncMock,
                return_value=wait_outcome,
            ),
        ):
            result = await _wait_for_coinvestigate_feedback(
                job_dir=job_dir,
                investigation_mode="coinvestigate",
                current_iteration=1,
                max_iterations=4,
            )

        assert result == wait_outcome
        # Should enter awaiting_feedback but must not flip back to running when cancelled.
        assert mock_update.await_count == 1
        assert mock_update.await_args.args == (job_dir, "awaiting_feedback")

    @pytest.mark.asyncio
    async def test_run_discovery_stops_when_cancelled_before_next_iteration(self, tmp_path):
        from openscientist.agent.base import IterationResult
        from openscientist.orchestrator.discovery import run_discovery_async

        job_id = str(uuid4())
        job_dir = tmp_path / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        from openscientist.knowledge_state import KnowledgeState

        ks = KnowledgeState(job_id, "Question?", 3)

        runtime = {
            "job_id": job_id,
            "research_question": "Question?",
            "max_iterations": 3,
            "use_hypotheses": False,
            "investigation_mode": "autonomous",
            "data_files": [],
        }

        mock_executor = MagicMock()
        mock_executor.shutdown = AsyncMock()
        mock_executor.prepare_job_workspace = AsyncMock()
        mock_executor.warm_model_profile = AsyncMock()
        mock_executor.run_iteration = AsyncMock(
            side_effect=[
                _REQUEST_TURN,
                IterationResult(
                    outcome=TurnOutcome.COMPLETED,
                    output="iteration 1 complete",
                    tool_calls=0,
                    transcript=[],
                ),
                AssertionError("second iteration should not run after cancellation"),
            ]
        )

        with (
            patch(
                "openscientist.orchestrator.discovery._load_runtime_context",
                new_callable=AsyncMock,
                return_value=runtime,
            ),
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=mock_executor,
            ),
            patch(
                "openscientist.orchestrator.discovery._run_report_generation_phase",
                new_callable=AsyncMock,
            ) as mock_report_phase,
            patch(
                "openscientist.orchestrator.discovery._persist_final_status",
                new_callable=AsyncMock,
                return_value="cancelled",
            ),
            patch("openscientist.orchestrator.discovery.update_job_status", new_callable=AsyncMock),
            patch("openscientist.orchestrator.discovery._append_iteration_artifacts"),
            patch("openscientist.orchestrator.discovery._sync_version_metadata"),
            patch(
                "openscientist.orchestrator.discovery.KnowledgeState.load_from_database",
                return_value=ks,
            ),
            patch("openscientist.orchestrator.discovery.increment_ks_iteration"),
            patch(
                "openscientist.orchestrator.discovery.get_stop_request",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "openscientist.orchestrator.discovery._get_job_status",
                new_callable=AsyncMock,
                side_effect=["running", "cancelled"],
                create=True,
            ),
        ):
            result = await run_discovery_async(job_dir)

        assert result["status"] == "cancelled"
        assert mock_executor.run_iteration.await_count == 2
        mock_report_phase.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_discovery_marks_failed_when_iteration_fails(self, tmp_path):
        from openscientist.agent.base import IterationResult
        from openscientist.orchestrator.discovery import run_discovery_async

        job_id = str(uuid4())
        job_dir = tmp_path / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        from openscientist.knowledge_state import KnowledgeState

        ks = KnowledgeState(job_id, "Question?", 3)

        runtime = {
            "job_id": job_id,
            "research_question": "Question?",
            "max_iterations": 3,
            "use_hypotheses": False,
            "investigation_mode": "autonomous",
            "data_files": [],
        }

        mock_executor = MagicMock()
        mock_executor.shutdown = AsyncMock()
        mock_executor.prepare_job_workspace = AsyncMock()
        mock_executor.warm_model_profile = AsyncMock()
        mock_executor.run_iteration = AsyncMock(
            side_effect=[
                _REQUEST_TURN,
                IterationResult(
                    outcome=TurnOutcome.COMPLETED,
                    output="iteration 1 complete",
                    tool_calls=0,
                    transcript=[],
                ),
                IterationResult(
                    outcome=TurnOutcome.FAILED,
                    output="",
                    tool_calls=0,
                    transcript=[],
                    error="iteration 2 exploded",
                ),
            ]
        )

        with (
            patch(
                "openscientist.orchestrator.discovery._load_runtime_context",
                new_callable=AsyncMock,
                return_value=runtime,
            ),
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=mock_executor,
            ),
            patch(
                "openscientist.orchestrator.discovery._run_report_generation_phase",
                new_callable=AsyncMock,
            ) as mock_report_phase,
            patch(
                "openscientist.orchestrator.discovery._persist_final_status",
                new_callable=AsyncMock,
                return_value="failed",
            ),
            patch("openscientist.orchestrator.discovery.update_job_status", new_callable=AsyncMock),
            patch("openscientist.orchestrator.discovery._append_iteration_artifacts"),
            patch("openscientist.orchestrator.discovery._sync_version_metadata"),
            patch(
                "openscientist.orchestrator.discovery.KnowledgeState.load_from_database",
                return_value=ks,
            ),
            patch("openscientist.orchestrator.discovery.increment_ks_iteration"),
            patch(
                "openscientist.orchestrator.discovery.get_stop_request",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "openscientist.orchestrator.discovery._get_job_status",
                new_callable=AsyncMock,
                return_value="running",
                create=True,
            ),
        ):
            result = await run_discovery_async(job_dir)

        assert result["status"] == "failed"
        mock_report_phase.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_coinvestigate_wait_stops_when_the_job_stopped_running(self, tmp_path):
        """The container must not pause for feedback once the job is no longer running."""
        from openscientist.orchestrator.discovery import (
            _DiscoveryCancelledError,
            _wait_for_coinvestigate_feedback,
        )

        job_dir = tmp_path / str(uuid4())
        job_dir.mkdir(parents=True, exist_ok=True)

        with (
            patch(
                "openscientist.orchestrator.discovery.update_job_status",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "openscientist.orchestrator.discovery.wait_for_feedback_or_timeout",
                new_callable=AsyncMock,
            ) as mock_wait,
        ):
            with pytest.raises(_DiscoveryCancelledError, match="no longer running"):
                await _wait_for_coinvestigate_feedback(
                    job_dir=job_dir,
                    investigation_mode="coinvestigate",
                    current_iteration=1,
                    max_iterations=4,
                )

        mock_wait.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_coinvestigate_wait_stops_when_the_job_ended_while_waiting(
        self, test_engine, tmp_path
    ):
        """A job that ended while the feedback panel was open is not resumed."""
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import AsyncSession

        from openscientist.database.models import Job
        from openscientist.orchestrator.discovery import (
            _DiscoveryCancelledError,
            _wait_for_coinvestigate_feedback,
        )

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            job = Job(research_question="Q?", status="cancelled")
            session.add(job)
            await session.commit()
        try:
            job_dir = tmp_path / str(job.id)
            job_dir.mkdir()
            with (
                patch(
                    "openscientist.orchestrator.discovery.update_job_status",
                    new_callable=AsyncMock,
                    side_effect=[True, False],
                ),
                patch(
                    "openscientist.orchestrator.discovery.wait_for_feedback_or_timeout",
                    new_callable=AsyncMock,
                    return_value={"outcome": "timeout", "feedback_text": None},
                ),
            ):
                with pytest.raises(_DiscoveryCancelledError, match="is cancelled"):
                    await _wait_for_coinvestigate_feedback(
                        job_dir=job_dir,
                        investigation_mode="coinvestigate",
                        current_iteration=1,
                        max_iterations=4,
                    )
        finally:
            async with test_engine.begin() as conn:
                await conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": job.id})

    @pytest.mark.asyncio
    async def test_executor_prep_stops_when_the_job_stopped_running(self, tmp_path):
        """The agent workspace is not prepared once the job is no longer running."""
        from openscientist.orchestrator.discovery import (
            _build_and_prepare_executor,
            _DiscoveryCancelledError,
        )

        job_dir = tmp_path / str(uuid4())
        job_dir.mkdir()
        runtime = {
            "job_id": job_dir.name,
            "use_hypotheses": False,
            "data_files": [str(job_dir / "data.csv")],
        }
        executor = MagicMock()
        executor.prepare_job_workspace = AsyncMock()

        with (
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=executor,
            ),
            patch(
                "openscientist.orchestrator.discovery.update_job_status",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            with pytest.raises(_DiscoveryCancelledError, match="no longer running"):
                await _build_and_prepare_executor(job_dir, runtime, "running")

        executor.prepare_job_workspace.assert_not_awaited()


# ─── guarded status writes ───────────────────────────────────────────


class TestGuardedStatusWrites:
    """A status write its guard refuses is reported as not applied."""

    @pytest.mark.asyncio
    async def test_update_of_an_invalid_job_id_is_not_applied(self, tmp_path):
        from openscientist.orchestrator.iteration import update_job_status

        job_dir = tmp_path / "not-a-uuid"
        job_dir.mkdir()

        assert await update_job_status(job_dir, "running", allowed_from=("running",)) is False

    @pytest.mark.asyncio
    async def test_a_database_error_reaches_the_caller(self, tmp_path):
        from openscientist.orchestrator.iteration import update_job_status

        job_dir = tmp_path / str(uuid4())
        job_dir.mkdir()

        def _broken_session():
            raise RuntimeError("connection refused")

        with pytest.raises(RuntimeError, match="connection refused"):
            await update_job_status(
                job_dir, "running", allowed_from=("running",), open_session=_broken_session
            )


class TestDiscoveryCompletion:
    """A finished run reports the progress persisted in the knowledge state."""

    @staticmethod
    def _runtime(job_id: str, max_iterations: int) -> dict:
        return {
            "job_id": job_id,
            "research_question": "Question?",
            "max_iterations": max_iterations,
            "use_hypotheses": False,
            "investigation_mode": "autonomous",
            "data_files": [],
        }

    @staticmethod
    def _executor(outcomes: list) -> MagicMock:
        executor = MagicMock()
        executor.shutdown = AsyncMock()
        executor.prepare_job_workspace = AsyncMock()
        executor.warm_model_profile = AsyncMock()
        executor.run_iteration = AsyncMock(side_effect=outcomes)
        return executor

    @pytest.mark.asyncio
    async def test_run_discovery_completes_and_reports_the_persisted_progress(self, tmp_path):
        from openscientist.agent.base import IterationResult, TurnOutcome
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.discovery import run_discovery_async

        job_id = str(uuid4())
        (tmp_path / job_id).mkdir(parents=True, exist_ok=True)

        ks = KnowledgeState(job_id, "Question?", 3)
        ks.add_finding("A finding", "evidence")
        ks.data["iteration"] = 3

        outcomes = [
            IterationResult(
                outcome=TurnOutcome.COMPLETED, output="iteration done", tool_calls=0, transcript=[]
            )
            for _ in range(4)
        ]

        with (
            patch(
                "openscientist.orchestrator.discovery._load_runtime_context",
                new_callable=AsyncMock,
                return_value=self._runtime(job_id, 3),
            ),
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=self._executor(outcomes),
            ) as mock_executor,
            patch(
                "openscientist.orchestrator.discovery._run_report_generation_phase",
                new_callable=AsyncMock,
            ),
            patch(
                "openscientist.orchestrator.discovery._persist_final_status",
                new_callable=AsyncMock,
                return_value="completed",
            ),
            patch("openscientist.orchestrator.discovery.update_job_status", new_callable=AsyncMock),
            patch("openscientist.orchestrator.discovery._append_iteration_artifacts"),
            patch("openscientist.orchestrator.discovery._sync_version_metadata"),
            patch(
                "openscientist.orchestrator.discovery.KnowledgeState.load_from_database",
                return_value=ks,
            ),
            patch("openscientist.orchestrator.discovery.increment_ks_iteration") as mock_increment,
            patch(
                "openscientist.orchestrator.discovery.get_stop_request",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "openscientist.orchestrator.discovery._get_job_status",
                new_callable=AsyncMock,
                return_value="running",
                create=True,
            ),
        ):
            result = await run_discovery_async(tmp_path / job_id)

        # Every iteration ran, the persisted iteration counter advanced, and the
        # result the caller sees carries the knowledge state's own progress.
        assert mock_executor.return_value.run_iteration.await_count == 4
        assert mock_increment.await_count == 2
        assert result == {
            "job_id": job_id,
            "status": "completed",
            "iterations": ks.data["iteration"],
            "findings": len(ks.data["findings"]),
        }

    @pytest.mark.asyncio
    async def test_regenerate_report_completes_and_reports_the_persisted_progress(self, tmp_path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.discovery import regenerate_report_async

        job_id = str(uuid4())
        (tmp_path / job_id).mkdir(parents=True, exist_ok=True)

        ks = KnowledgeState(job_id, "Question?", 2)
        ks.add_finding("A finding", "evidence")
        ks.data["iteration"] = 2

        with (
            patch(
                "openscientist.orchestrator.discovery._load_runtime_context",
                new_callable=AsyncMock,
                return_value=self._runtime(job_id, 2),
            ),
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=self._executor([]),
            ),
            patch(
                "openscientist.orchestrator.discovery._run_report_generation_phase",
                new_callable=AsyncMock,
            ),
            patch(
                "openscientist.orchestrator.discovery._persist_final_status",
                new_callable=AsyncMock,
                return_value="completed",
            ),
            patch("openscientist.orchestrator.discovery.update_job_status", new_callable=AsyncMock),
            patch("openscientist.orchestrator.discovery._sync_version_metadata"),
            patch(
                "openscientist.orchestrator.discovery.KnowledgeState.load_from_database",
                return_value=ks,
            ),
        ):
            result = await regenerate_report_async(tmp_path / job_id)

        assert result == {
            "job_id": job_id,
            "status": "completed",
            "iterations": ks.data["iteration"],
            "findings": len(ks.data["findings"]),
        }

    @pytest.mark.asyncio
    async def test_a_failed_regeneration_still_reports_the_persisted_progress(self, tmp_path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.discovery import regenerate_report_async

        job_id = str(uuid4())
        (tmp_path / job_id).mkdir(parents=True, exist_ok=True)

        ks = KnowledgeState(job_id, "Question?", 2)
        ks.add_finding("A finding", "evidence")
        ks.data["iteration"] = 2

        with (
            patch(
                "openscientist.orchestrator.discovery._load_runtime_context",
                new_callable=AsyncMock,
                return_value=self._runtime(job_id, 2),
            ),
            patch(
                "openscientist.orchestrator.discovery._build_agent_executor",
                return_value=self._executor([]),
            ),
            patch(
                "openscientist.orchestrator.discovery._run_report_generation_phase",
                new_callable=AsyncMock,
                side_effect=RuntimeError("report exploded"),
            ),
            patch("openscientist.orchestrator.discovery.update_job_status", new_callable=AsyncMock),
            patch("openscientist.orchestrator.discovery._sync_version_metadata"),
            patch(
                "openscientist.orchestrator.discovery.KnowledgeState.load_from_database",
                return_value=ks,
            ),
        ):
            result = await regenerate_report_async(tmp_path / job_id)

        # The caller still learns the persisted progress behind the failure,
        # and an unexpected error is named by its type and where it was raised.
        error = result.pop("error")
        assert error.startswith("RuntimeError: report exploded (raised in ")
        assert result == {
            "job_id": job_id,
            "status": "failed",
            "iterations": ks.data["iteration"],
            "findings": len(ks.data["findings"]),
        }


# ─── increment_ks_iteration ──────────────────────────────────────────


class TestIncrementKsIteration:
    """Tests for atomic iteration increment."""

    @pytest.mark.asyncio
    async def test_increments_iteration(self):
        from openscientist.knowledge_state import KnowledgeState

        ks = KnowledgeState("job1", "Q?", 10)
        ks.data["iteration"] = 3

        with (
            patch(
                "openscientist.orchestrator.iteration.KnowledgeState.load_from_database",
                return_value=ks,
            ),
            patch(
                "openscientist.orchestrator.iteration.KnowledgeState.save_to_database",
            ) as mock_save,
        ):
            await increment_ks_iteration("job1")

        assert ks.data["iteration"] == 4
        mock_save.assert_awaited_once_with("job1")

    @pytest.mark.asyncio
    async def test_preserves_other_fields(self):
        from openscientist.knowledge_state import KnowledgeState

        ks = KnowledgeState("job1", "Q?", 10)
        ks.data["iteration"] = 1
        ks.data["findings"] = [{"id": "F001"}]
        ks.data["hypotheses"] = []

        with (
            patch(
                "openscientist.orchestrator.iteration.KnowledgeState.load_from_database",
                return_value=ks,
            ),
            patch(
                "openscientist.orchestrator.iteration.KnowledgeState.save_to_database",
            ),
        ):
            await increment_ks_iteration("job1")

        assert ks.data["iteration"] == 2
        assert len(ks.data["findings"]) == 1
        assert ks.data["hypotheses"] == []


# ─── ClaudeCodeAgent.prepare_job_workspace ────────────────────────────


class TestWriteSkillsToClaudeDir:
    """ClaudeCodeAgent writes CLAUDE.md plus flat skill files into .claude/."""

    def _make_skill(self, *, name, category, slug, description=None, content="Skill content."):
        skill = MagicMock()
        skill.name = name
        skill.category = category
        skill.slug = slug
        skill.description = description
        skill.content = content
        return skill

    async def _prepare(self, tmp_path, skills):
        from openscientist.agent.base import AgentConfig
        from openscientist.agent.claude_code_agent import ClaudeCodeAgent
        from tests.helpers import StubClaudeProvider

        agent = ClaudeCodeAgent(AgentConfig(job_dir=tmp_path), StubClaudeProvider())
        with (
            patch("openscientist.database.session.async_session_local") as mock_session_cls,
            patch(
                "openscientist.prompts.get_enabled_skills", new_callable=AsyncMock
            ) as mock_get_skills,
        ):
            mock_get_skills.return_value = skills
            mock_cm = AsyncMock()
            mock_cm.__aenter__ = AsyncMock(return_value=mock_cm)
            mock_cm.__aexit__ = AsyncMock(return_value=False)
            mock_session_cls.return_value = mock_cm
            await agent.prepare_job_workspace()

    @pytest.mark.asyncio
    async def test_writes_skill_files(self, tmp_path):
        skill = self._make_skill(
            name="Hypothesis Generation",
            category="analysis",
            slug="hypothesis-generation",
            description="How to form hypotheses",
            content="Step 1: ...\nStep 2: ...",
        )
        await self._prepare(tmp_path, [skill])

        skills_dir = tmp_path / ".claude" / "skills"
        assert skills_dir.is_dir()
        md_file = skills_dir / "analysis--hypothesis-generation.md"
        assert md_file.exists()
        content = md_file.read_text(encoding="utf-8")
        assert "# Hypothesis Generation" in content
        assert "*Category: analysis*" in content
        assert "How to form hypotheses" in content
        assert "Step 1:" in content

    @pytest.mark.asyncio
    async def test_no_skills_does_not_create_skills_dir(self, tmp_path):
        await self._prepare(tmp_path, [])

        # .claude/ dir and CLAUDE.md are always written; skills/ subdir is not
        assert (tmp_path / ".claude" / "CLAUDE.md").exists()
        assert not (tmp_path / ".claude" / "skills").exists()

    @pytest.mark.asyncio
    async def test_skill_without_description(self, tmp_path):
        skill = self._make_skill(
            name="Stopping Criteria",
            category="workflow",
            slug="stopping-criteria",
            description=None,
            content="Stop when done.",
        )
        await self._prepare(tmp_path, [skill])

        md_file = tmp_path / ".claude" / "skills" / "workflow--stopping-criteria.md"
        assert md_file.exists()
        content = md_file.read_text(encoding="utf-8")
        assert "# Stopping Criteria" in content
        assert "Stop when done." in content

    @pytest.mark.asyncio
    async def test_always_writes_job_claude_md(self, tmp_path):
        await self._prepare(tmp_path, [])

        claude_md = tmp_path / ".claude" / "CLAUDE.md"
        assert claude_md.exists()
        content = claude_md.read_text(encoding="utf-8")
        assert "OpenScientist: Scientific Hypothesis Agent for Novel Discovery" in content
        assert "execute_code" in content

    @pytest.mark.asyncio
    async def test_writes_multiple_skill_files(self, tmp_path):
        skills = [
            self._make_skill(name="Skill A", category="cat1", slug="skill-a", content="Content A"),
            self._make_skill(name="Skill B", category="cat2", slug="skill-b", content="Content B"),
        ]
        await self._prepare(tmp_path, skills)

        skills_dir = tmp_path / ".claude" / "skills"
        assert len(list(skills_dir.glob("*.md"))) == 2
        assert (skills_dir / "cat1--skill-a.md").exists()
        assert (skills_dir / "cat2--skill-b.md").exists()


# ─── create_job ───────────────────────────────────────────────────────


class TestCreateJob:
    """Tests for job creation."""

    def test_creates_job_directory(self, tmp_path):
        from openscientist.orchestrator import create_job

        job_id = str(uuid4())
        data_file = tmp_path / "test.csv"
        data_file.write_text("a,b\n1,2\n")

        with (
            patch("openscientist.orchestrator.setup._persist_data_files_to_db"),
            patch("openscientist.orchestrator.setup.KnowledgeState.save_to_database_sync"),
        ):
            job_dir = create_job(
                job_id=job_id,
                research_question="Why?",
                data_files=[data_file],
                max_iterations=5,
                jobs_dir=tmp_path,
            )

        assert job_dir.exists()
        assert not (job_dir / "config.json").exists()
        assert not (job_dir / "knowledge_state.json").exists()
        assert (job_dir / "data").is_dir()
        assert (job_dir / "provenance").is_dir()

    def test_knowledge_state_contents(self, tmp_path):
        from openscientist.orchestrator import create_job

        job_id = str(uuid4())
        data_file = tmp_path / "test.csv"
        data_file.write_text("a,b\n1,2\n")

        captured: dict[str, Any] = {}

        def _capture_save(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            captured["data"] = self.to_dict()

        with (
            patch("openscientist.orchestrator.setup._persist_data_files_to_db"),
            patch(
                "openscientist.orchestrator.setup.KnowledgeState.save_to_database_sync",
                autospec=True,
                side_effect=_capture_save,
            ),
        ):
            create_job(
                job_id=job_id,
                research_question="What is X?",
                data_files=[data_file],
                max_iterations=15,
                jobs_dir=tmp_path,
            )

        ks = captured["data"]

        assert ks["config"]["job_id"] == job_id
        assert ks["config"]["research_question"] == "What is X?"
        assert ks["config"]["max_iterations"] == 15

    def test_copies_data_file(self, tmp_path):
        from openscientist.orchestrator import create_job

        job_id = str(uuid4())
        data_file = tmp_path / "input_data.csv"
        data_file.write_text("x,y\n1,2\n3,4\n")

        with (
            patch("openscientist.orchestrator.setup._persist_data_files_to_db"),
            patch("openscientist.orchestrator.setup.KnowledgeState.save_to_database_sync"),
        ):
            job_dir = create_job(
                job_id=job_id,
                research_question="Q?",
                data_files=[data_file],
                max_iterations=5,
                jobs_dir=tmp_path,
            )

        copied = job_dir / "data" / "input_data.csv"
        assert copied.exists()
        assert copied.read_text() == "x,y\n1,2\n3,4\n"

    def test_no_data_files(self, tmp_path):
        from openscientist.orchestrator import create_job

        captured: dict[str, Any] = {}

        def _capture_save(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            captured["data"] = self.to_dict()

        with (
            patch("openscientist.orchestrator.setup._persist_data_files_to_db"),
            patch(
                "openscientist.orchestrator.setup.KnowledgeState.save_to_database_sync",
                autospec=True,
                side_effect=_capture_save,
            ),
        ):
            create_job(
                job_id=str(uuid4()),
                research_question="Literature only?",
                data_files=[],
                max_iterations=5,
                jobs_dir=tmp_path,
            )

        ks = captured["data"]
        assert ks["data_summary"]["files"] == []
        assert ks["data_summary"]["file_type"] == "none"


# ─── build_report_prompt ─────────────────────────────────────────────


class TestBuildReportPrompt:
    """Tests for report prompt construction."""

    def test_report_rules_go_last_and_replace_the_lines_they_contradict(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "Do the groups differ?", 10)
        ks.add_finding("No feature passes correction", "0 of 100")
        rules = "## Verdict first\n\nState the verdict before the title."

        plain = build_report_prompt("Do the groups differ?", ks, context_window_tokens=131072)
        ruled = build_report_prompt(
            "Do the groups differ?", ks, context_window_tokens=131072, report_rules=rules
        )

        assert "1 findings confirmed" in plain
        assert "synthesize findings into a coherent" in plain
        assert "Verdict first" not in plain

        assert ruled.rstrip().endswith("State the verdict before the title.")
        assert "1 findings recorded" in ruled
        assert "findings confirmed" not in ruled
        assert "synthesize findings into a coherent" not in ruled
        assert "only if the verdict below is" in ruled

    _SEGMENT_QUESTION = (
        "Pick a disease from MONDO by SPARQL, read its genomic segment from hg38, draw it "
        "colour coded by nucleotide and say where the segment sits in the nucleus."
    )
    _SEGMENT_ITEMS = (
        "a disease picked from MONDO by SPARQL",
        "its genomic segment read from hg38",
        "the segment drawn colour coded by nucleotide",
        "where the segment sits in the nucleus",
    )

    @staticmethod
    def _structure(prompt: str) -> str:
        return prompt[prompt.index("2. **Report structure:**") : prompt.index("3. **Formatting:**")]

    def test_a_request_to_test_keeps_the_verdict_prompt(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "Do the groups differ?", 10)
        ks.add_finding("No feature passes correction", "0 of 100")
        rules = "## Verdict first\n\nState the verdict before the title."
        unrecorded = build_report_prompt(
            "Do the groups differ?", ks, context_window_tokens=131072, report_rules=rules
        )

        ks.data["config"]["requested_items"] = [
            {"kind": "test", "label": "whether the groups differ"}
        ]
        recorded = build_report_prompt(
            "Do the groups differ?", ks, context_window_tokens=131072, report_rules=rules
        )

        assert recorded == unrecorded

    def test_a_request_for_deliverables_opens_with_them_in_the_order_asked(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", self._SEGMENT_QUESTION, 10)
        ks.add_finding("The segment is speckle-proximal in erythroid cells", "p = 0.0167")
        ks.data["config"]["requested_items"] = [
            {"kind": "deliverable", "label": label} for label in self._SEGMENT_ITEMS
        ]
        rules = "## Verdict first\n\nState the verdict before the title."

        prompt = build_report_prompt(
            self._SEGMENT_QUESTION, ks, context_window_tokens=131072, report_rules=rules
        )
        structure = self._structure(prompt)

        first_section = structure.splitlines()[1]
        assert "in this order" in first_section
        positions = [structure.index(label) for label in self._SEGMENT_ITEMS]
        assert positions == sorted(positions)
        assert "**Summary**" not in structure
        assert "Mechanistic Model" not in structure
        assert "verdict" not in structure.lower()
        # The rules still govern every statistical claim the report makes.
        assert prompt.rstrip().endswith("State the verdict before the title.")
        assert "1 findings recorded" in prompt

    def test_a_test_among_deliverables_carries_its_verdict_in_its_own_section(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "Draw the segment and test whether it is lamina-bound.", 10)
        ks.data["config"]["requested_items"] = [
            {"kind": "deliverable", "label": "the segment drawn colour coded"},
            {"kind": "test", "label": "whether the segment is lamina-bound"},
        ]
        rules = "## Verdict first\n\nState the verdict before the title."

        prompt = build_report_prompt(
            "Draw the segment and test whether it is lamina-bound.",
            ks,
            context_window_tokens=131072,
            report_rules=rules,
        )
        structure = self._structure(prompt)

        drawing, test = (
            next(line for line in structure.splitlines() if label in line)
            for label in ("the segment drawn colour coded", "whether the segment is lamina-bound")
        )
        assert structure.index(drawing) < structure.index(test)
        assert "verdict" not in drawing.lower()
        assert "verdict block opens this section" in test
        assert "only if the verdict of a test above is" in structure
        assert "**Summary**" not in structure

    def test_uses_concise_outline(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "What causes X?", 10)

        # Add 5 findings
        for i in range(5):
            ks.add_finding(f"Finding {i + 1}", f"evidence-{i + 1}")

        # Add iteration summaries
        ks.add_iteration_summary(1, "Explored data", strapline="Data exploration")
        ks.add_iteration_summary(2, "Tested hypothesis A", strapline="Hypothesis A test")

        prompt = build_report_prompt("What causes X?", ks, context_window_tokens=131072)

        # All 5 finding TITLES should appear (outline omits evidence strings)
        for i in range(5):
            assert f"Finding {i + 1}" in prompt

        # Iteration straplines should appear
        assert "Data exploration" in prompt
        assert "Hypothesis A test" in prompt
        assert "Investigation Timeline" in prompt

        # Prompt should no longer instruct file-based context loading.
        assert "knowledge_state.json" not in prompt

        # Standard report instructions should still be present
        assert "Summary" in prompt
        # The consensus is a separate turn now, not part of the report prompt.
        assert "set_consensus_answer" not in prompt

    def test_report_prompt_includes_abstracts(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "What causes X?", 10)
        ks.add_literature(
            "12345678", "A Relevant Paper", "This study demonstrates that X causes Y."
        )
        prompt = build_report_prompt("What causes X?", ks, context_window_tokens=131072)

        # Abstract should flow through to the report prompt for citation grounding
        assert "This study demonstrates that X causes Y." in prompt
        assert "PMID: 12345678" in prompt

    def test_report_prompt_has_citation_integrity_instruction(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "What causes X?", 10)
        prompt = build_report_prompt("What causes X?", ks, context_window_tokens=131072)
        assert "do not infer paper content from titles alone" in prompt

    def test_report_prompt_names_the_file_write_tool(self):
        # The model must be told exactly which tool to call, not "your
        # file-writing tool", so it invokes it instead of printing the call.
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import (
            build_report_prompt,
            build_report_retry_prompt,
        )

        ks = KnowledgeState("j1", "What causes X?", 10)
        prompt = build_report_prompt(
            "What causes X?", ks, file_write_tool="apply_patch", context_window_tokens=131072
        )
        assert "`apply_patch`" in prompt
        assert "your file-writing tool" not in prompt
        retry = build_report_retry_prompt(
            "What causes X?", ks, file_write_tool="apply_patch", context_window_tokens=131072
        )
        assert "`apply_patch`" in retry

    def test_report_prompt_has_citation_snippet_instruction(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "What causes X?", 10)
        prompt = build_report_prompt("What causes X?", ks, context_window_tokens=131072)
        assert "use the provided citation snippets" in prompt

    def test_report_prompt_includes_finding_citations(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "What causes X?", 10)
        ks.add_literature("99999999", "A Study", "significant correlation was found")
        ks.add_finding(
            "X correlates with Y",
            "r=0.85, p<0.001",
            citations=[
                {
                    "pmid": "99999999",
                    "snippet": "significant correlation was found",
                    "explanation": "Direct evidence",
                }
            ],
        )
        prompt = build_report_prompt("What causes X?", ks, context_window_tokens=131072)
        assert "PMID:99999999" in prompt
        assert "significant correlation was found" in prompt

    def test_report_prompt_includes_job_description(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt

        ks = KnowledgeState("j1", "What causes X?", 10)
        prompt = build_report_prompt(
            "What causes X?",
            ks,
            description="Emphasize validated clinical endpoints.",
            context_window_tokens=131072,
        )
        assert "Additional job context" in prompt
        assert "Emphasize validated clinical endpoints." in prompt


# ─── _save_transcript ─────────────────────────────────────────────────


class TestSaveTranscript:
    """Tests for _save_transcript()."""

    def test_writes_json_list(self, tmp_path):
        from openscientist.orchestrator.discovery import _save_transcript
        from openscientist.transcript import AssistantText, UserPrompt, load_transcript

        path = tmp_path / "transcript.json"
        transcript = [UserPrompt(text="hello"), AssistantText(text="hi")]
        _save_transcript(path, transcript)

        loaded = load_transcript(path)
        assert loaded == transcript


# ─── _append_log ──────────────────────────────────────────────────────


class TestAppendLog:
    """Tests for _append_log()."""

    def test_creates_file_in_write_mode(self, tmp_path):
        from openscientist.orchestrator.discovery import _append_log

        log_file = tmp_path / "log.txt"
        _append_log(log_file, 1, "prompt1", "output1", 5, write=True)

        content = log_file.read_text(encoding="utf-8")
        assert "Iteration 1" in content
        assert "prompt1" in content
        assert "output1" in content
        assert "Tool calls: 5" in content

    def test_appends_to_existing_file(self, tmp_path):
        from openscientist.orchestrator.discovery import _append_log

        log_file = tmp_path / "log.txt"
        _append_log(log_file, 1, "p1", "o1", 3, write=True)
        _append_log(log_file, 2, "p2", "o2", 7, write=False)

        content = log_file.read_text(encoding="utf-8")
        assert "Iteration 1" in content
        assert "Iteration 2" in content


# ─── build_initial_prompt ──────────────────────────────────────────────


class TestBuildInitialPrompt:
    """Tests for build_initial_prompt()."""

    def test_with_data_files(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_initial_prompt

        ks = KnowledgeState("j1", "Why X?", 10)
        ks.set_data_summary({"files": ["data.csv"], "file_type": "csv", "file_size_mb": 1.5})

        prompt = build_initial_prompt("Why X?", 10, ["data.csv"], ks, tool_prefix="")
        assert "Why X?" in prompt
        assert "data.csv" in prompt
        assert "iteration 1 of 10" in prompt
        # Setup never records columns or sample counts, so the prompt must not
        # claim them.
        assert "Columns:" not in prompt
        assert "Samples:" not in prompt

    def test_no_data_files(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_initial_prompt

        ks = KnowledgeState("j1", "Lit only?", 5)

        prompt = build_initial_prompt("Lit only?", 5, [], ks, tool_prefix="")
        assert "No data files" in prompt
        assert "literature search" in prompt

    def test_includes_job_description(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_initial_prompt

        ks = KnowledgeState("j1", "Why X?", 10)
        prompt = build_initial_prompt(
            "Why X?",
            10,
            [],
            ks,
            description="Prioritize longitudinal cohort evidence.",
            tool_prefix="",
        )
        assert "Additional job context" in prompt
        assert "Prioritize longitudinal cohort evidence." in prompt

    def test_frames_set_status_as_not_progress(self):
        # The model used to stall after the "REQUIRED first call set_status"
        # framing. The prompt must now make clear a status is not progress and
        # the iteration is not complete without real analysis.
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_initial_prompt

        ks = KnowledgeState("j1", "Why X?", 10)
        prompt = build_initial_prompt("Why X?", 10, ["data.csv"], ks, tool_prefix="")
        assert "not progress" in prompt
        assert "not complete until" in prompt
        assert "your very first tool call must be set_status" not in prompt.lower()


# ─── build_iteration_prompt ────────────────────────────────────────────


class TestBuildIterationPrompt:
    """Tests for build_iteration_prompt()."""

    def test_with_feedback(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_iteration_prompt

        ks = KnowledgeState("j1", "Q?", 10)
        prompt = build_iteration_prompt(3, 10, ks, pending_feedback="Focus on X", tool_prefix="")
        assert "Scientist Feedback" in prompt
        assert "Focus on X" in prompt

    def test_no_feedback(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_iteration_prompt

        ks = KnowledgeState("j1", "Q?", 10)
        prompt = build_iteration_prompt(2, 10, ks, pending_feedback=None, tool_prefix="")
        assert "Scientist Feedback" not in prompt
        assert "Iteration 2 of 10" in prompt

    def test_includes_job_description(self):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_iteration_prompt

        ks = KnowledgeState("j1", "Q?", 10)
        prompt = build_iteration_prompt(
            2,
            10,
            ks,
            description="Stay focused on the uploaded assay design.",
            tool_prefix="",
        )
        assert "Additional job context" in prompt
        assert "Stay focused on the uploaded assay design." in prompt

    def test_forbids_status_only_turns(self):
        # Directly counters the observed "narrate intent then stall" failure:
        # a turn that only sets a status must be called out as a wasted iteration.
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_iteration_prompt

        ks = KnowledgeState("j1", "Q?", 10)
        prompt = build_iteration_prompt(3, 10, ks, tool_prefix="")
        assert "not progress" in prompt
        assert "wastes the iteration" in prompt
        assert "not complete until" in prompt

    def test_does_not_tell_model_to_label_summaries_with_iteration_number(self):
        # Regression: instructing the model to call its summary "Iteration N"
        # made gpt-oss:20b prefix every strapline, which the UI then duplicated
        # as "Iteration N: Iteration N: ...". The number is added by the system.
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import (
            build_initial_prompt,
            build_iteration_prompt,
        )

        ks = KnowledgeState("j1", "Q?", 10)
        for prompt in (
            build_iteration_prompt(3, 10, ks, tool_prefix=""),
            build_initial_prompt("Q?", 10, [], ks, tool_prefix=""),
        ):
            assert "in summaries" not in prompt
            assert "Refer to" not in prompt


class TestReportGenerationPhase:
    """Report and consensus turns, each with bounded retries (the model writes
    each deliverable itself, and the job fails honestly only if attempts run out)."""

    def test_prompts_are_focused(self):
        from openscientist.orchestrator.iteration import (
            build_consensus_prompt,
            build_consensus_retry_prompt,
        )

        consensus = build_consensus_prompt("Does X cause Y?", tool_prefix="")
        assert "set_consensus_answer" in consensus
        assert "Does X cause Y?" in consensus
        assert "set_consensus_answer" in build_consensus_retry_prompt(
            "Does X cause Y?", tool_prefix=""
        )

    def test_report_retry_prompt_is_self_contained(self, tmp_path: Path):
        """The retry must restate the whole task, not just remind the model to
        write a file. A weak model re-anchors on the last instruction, so the
        retry has to carry the findings outline, the required structure, and the
        exact path -- everything the first attempt had -- plus a correction that
        rejects describing the report instead of writing it."""
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import (
            build_report_prompt,
            build_report_retry_prompt,
        )

        ks = KnowledgeState("j", "What causes X?", 3)
        retry = build_report_retry_prompt(
            "What causes X?", ks, job_dir=tmp_path, context_window_tokens=131072
        )
        base = build_report_prompt(
            "What causes X?", ks, job_dir=tmp_path, context_window_tokens=131072
        )

        # The exact write path and the research question both survive.
        report_path = str(tmp_path.resolve() / "final_report.md")
        assert report_path in retry
        assert "What causes X?" in retry
        # The retry embeds the full self-contained spec verbatim ...
        assert base in retry
        # ... behind a correction that names the failure mode (printed/described
        # instead of written) so the model does not repeat it.
        assert retry.index("That output is rejected") < retry.index(base)
        assert "describe" in retry.lower()

    @staticmethod
    def _executor(record: list) -> SimpleNamespace:
        from openscientist.agent.base import IterationResult

        async def fake_run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            record.append((prompt, reset_session))
            return IterationResult(
                outcome=TurnOutcome.COMPLETED, output="", tool_calls=0, transcript=[]
            )

        return SimpleNamespace(
            run_iteration=fake_run,
            file_write_tool="Write",
            skills_subdir=None,
            model_profile=SimpleNamespace(context_window_tokens=131072),
            prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""),
        )

    @pytest.mark.asyncio
    async def test_report_turn_succeeds_first_attempt(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        calls: list[tuple[str, bool]] = []
        with (
            patch.object(report, "build_report_prompt", return_value="FULL"),
            patch.object(report, "_ensure_report_written", return_value=True),
        ):
            _, ok = await report._run_report_turn(
                self._executor(calls),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
                ks,
                None,
            )
        assert ok is True
        assert calls == [("FULL", False)]  # one attempt, continues the session

    @pytest.mark.asyncio
    async def test_report_turn_retries_until_written(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        calls: list[tuple[str, bool]] = []
        with (
            patch.object(report, "build_report_prompt", return_value="FULL"),
            patch.object(report, "build_report_retry_prompt", return_value="RETRY"),
            patch.object(report, "_ensure_report_written", side_effect=[False, True]),
        ):
            _, ok = await report._run_report_turn(
                self._executor(calls),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
                ks,
                None,
            )
        assert ok is True
        # The full prompt, then a focused retry, both continue the same session.
        assert calls == [("FULL", False), ("RETRY", False)]

    @pytest.mark.asyncio
    async def test_report_turn_gives_up_after_max(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        calls: list[tuple[str, bool]] = []
        with (
            patch.object(report, "build_report_prompt", return_value="FULL"),
            patch.object(report, "build_report_retry_prompt", return_value="RETRY"),
            patch.object(report, "_ensure_report_written", return_value=False),
        ):
            _, ok = await report._run_report_turn(
                self._executor(calls),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
                ks,
                None,
            )
        assert ok is False
        assert len(calls) == report._MAX_REPORT_ATTEMPTS

    @pytest.mark.asyncio
    async def test_consensus_retries_until_recorded(self, tmp_path: Path):
        from openscientist.agent.base import IterationResult
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        calls: list[str] = []

        async def fake_run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            calls.append(prompt)
            if len(calls) == 2:  # model records it on the second attempt
                ks.data["consensus_answer"] = "A"
            return IterationResult(
                outcome=TurnOutcome.COMPLETED, output="", tool_calls=0, transcript=[]
            )

        with patch.object(KnowledgeState, "load_from_database", return_value=ks):
            await report._set_consensus_answer(
                SimpleNamespace(
                    run_iteration=fake_run,
                    file_write_tool="Write",
                    skills_subdir=None,
                    model_profile=SimpleNamespace(context_window_tokens=131072),
                    prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""),
                ),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
            )
        assert ks.data["consensus_answer"] == "A"
        assert len(calls) == 2  # first attempt + one retry

    @pytest.mark.asyncio
    async def test_consensus_rejects_stale_baseline(self, tmp_path: Path):
        # On regeneration the KS already holds the prior run's consensus. A turn
        # that does not write a new one must NOT be accepted as fresh, so the
        # model is re-asked until attempts run out (the stale value is never
        # mistaken for this turn's output).
        from openscientist.agent.base import IterationResult
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        ks.data["consensus_answer"] = "STALE from a prior run"
        calls: list[str] = []

        async def fake_run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            calls.append(prompt)  # never writes a new consensus
            return IterationResult(
                outcome=TurnOutcome.COMPLETED, output="", tool_calls=0, transcript=[]
            )

        with patch.object(KnowledgeState, "load_from_database", return_value=ks):
            await report._set_consensus_answer(
                SimpleNamespace(
                    run_iteration=fake_run,
                    file_write_tool="Write",
                    skills_subdir=None,
                    prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""),
                ),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
            )
        # Re-asked the full budget; the stale value was never accepted as fresh.
        assert len(calls) == report._MAX_CONSENSUS_ATTEMPTS

    @pytest.mark.asyncio
    async def test_consensus_accepts_a_freshly_changed_answer_over_baseline(self, tmp_path: Path):
        from openscientist.agent.base import IterationResult
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        ks.data["consensus_answer"] = "OLD"
        calls: list[str] = []

        async def fake_run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            calls.append(prompt)
            if len(calls) == 2:  # model writes a NEW consensus on the second attempt
                ks.data["consensus_answer"] = "NEW"
            return IterationResult(
                outcome=TurnOutcome.COMPLETED, output="", tool_calls=0, transcript=[]
            )

        with patch.object(KnowledgeState, "load_from_database", return_value=ks):
            await report._set_consensus_answer(
                SimpleNamespace(
                    run_iteration=fake_run,
                    file_write_tool="Write",
                    skills_subdir=None,
                    prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""),
                ),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
            )
        assert ks.data["consensus_answer"] == "NEW"
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_phase_happy_path(self, tmp_path: Path):
        from openscientist.agent.base import IterationResult
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        ks.data["consensus_answer"] = "A"

        async def fake_run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            return IterationResult(
                outcome=TurnOutcome.COMPLETED, output="", tool_calls=0, transcript=[]
            )

        with (
            patch.object(KnowledgeState, "load_from_database", return_value=ks),
            patch.object(report, "build_report_prompt", return_value="R"),
            patch.object(report, "_save_report_transcript"),
            patch.object(report, "_ensure_report_written", return_value=True),
            patch.object(report, "_write_report_html", new=AsyncMock()) as write_html,
            patch.object(report, "_begin_report_phase", new=AsyncMock()),
        ):
            outcome = await report._run_report_generation_phase(
                SimpleNamespace(
                    run_iteration=fake_run,
                    file_write_tool="Write",
                    skills_subdir=None,
                    model_profile=SimpleNamespace(context_window_tokens=131072),
                    prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""),
                ),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
            )
        assert outcome.success is True
        write_html.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_phase_fails_when_report_never_written(self, tmp_path: Path):
        from openscientist.agent.base import IterationResult
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator import report

        ks = KnowledgeState("j", "Q?", 3)
        calls: list[str] = []

        async def fake_run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            calls.append(prompt)
            return IterationResult(
                outcome=TurnOutcome.FAILED, output="", tool_calls=0, transcript=[], error="x"
            )

        with (
            patch.object(KnowledgeState, "load_from_database", return_value=ks),
            patch.object(report, "build_report_prompt", return_value="R"),
            patch.object(report, "build_report_retry_prompt", return_value="RETRY"),
            patch.object(report, "_save_report_transcript"),
            patch.object(report, "_ensure_report_written", return_value=False),
            patch.object(report, "_begin_report_phase", new=AsyncMock()),
        ):
            outcome = await report._run_report_generation_phase(
                SimpleNamespace(
                    run_iteration=fake_run,
                    file_write_tool="Write",
                    skills_subdir=None,
                    model_profile=SimpleNamespace(context_window_tokens=131072),
                    prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""),
                ),  # type: ignore[arg-type]
                tmp_path,
                "Q?",
            )
        assert outcome.success is False
        # Report attempted _MAX times, so the consensus turn is never reached.
        assert len(calls) == report._MAX_REPORT_ATTEMPTS


class TestEnsureReportWritten:
    """Freshness check: a stale report from a prior run must not be mistaken
    for fresh output (the bug that made report regeneration a silent no-op)."""

    @staticmethod
    def _result():
        from openscientist.agent.base import IterationResult

        return IterationResult(
            outcome=TurnOutcome.COMPLETED, output="", tool_calls=0, transcript=[]
        )

    def test_missing_file_is_not_written(self, tmp_path: Path):
        from openscientist.orchestrator.report import _ensure_report_written

        assert _ensure_report_written(tmp_path / "final_report.md", self._result()) is False

    def test_existing_file_no_baseline_is_written(self, tmp_path: Path):
        from openscientist.orchestrator.report import _ensure_report_written

        report = tmp_path / "final_report.md"
        report.write_text("content")
        # No baseline (fresh job): existence is sufficient.
        assert _ensure_report_written(report, self._result()) is True

    def test_stale_file_unchanged_since_baseline_is_not_written(self, tmp_path: Path):
        from openscientist.orchestrator.report import _ensure_report_written

        report = tmp_path / "final_report.md"
        report.write_text("stale report from a previous run")
        baseline = report.stat().st_mtime_ns
        # The model claimed success but never rewrote the file: mtime == baseline.
        assert _ensure_report_written(report, self._result(), baseline_mtime_ns=baseline) is False

    def test_freshly_rewritten_file_is_written(self, tmp_path: Path):
        from openscientist.orchestrator.report import _ensure_report_written

        report = tmp_path / "final_report.md"
        report.write_text("stale")
        baseline = report.stat().st_mtime_ns - 1_000_000  # report is now strictly newer
        assert _ensure_report_written(report, self._result(), baseline_mtime_ns=baseline) is True

    def test_nested_fresh_report_is_moved_into_place(self, tmp_path: Path):
        from openscientist.orchestrator.report import _ensure_report_written

        report = tmp_path / "final_report.md"
        nested = tmp_path / "sub" / "final_report.md"
        nested.parent.mkdir()
        nested.write_text("agent nested it here")
        # No stale top-level file and no baseline: the nested file is recovered.
        assert _ensure_report_written(report, self._result()) is True
        assert report.exists() and report.read_text() == "agent nested it here"


class TestReportOutlineBudget:
    """The outline's budget must scale with the model's context window."""

    def test_budget_scales_with_context_and_has_a_floor(self):
        from openscientist.orchestrator.iteration import (
            _REPORT_PROMPT_CHARS_PER_TOKEN,
            _REPORT_PROMPT_MIN_OUTLINE_CHARS,
            _REPORT_PROMPT_RESERVE_TOKENS,
            _report_outline_budget_chars,
        )

        big = _report_outline_budget_chars(131072)
        small = _report_outline_budget_chars(16384)
        assert big > small
        assert big == int((131072 - _REPORT_PROMPT_RESERVE_TOKENS) * _REPORT_PROMPT_CHARS_PER_TOKEN)
        # A context smaller than the reserve clamps to the floor, never negative.
        assert _report_outline_budget_chars(1000) == _REPORT_PROMPT_MIN_OUTLINE_CHARS


class TestRunReportTurnIntegration:
    """Exercise _run_report_turn against a real file on disk: freshness check,
    retries, and the file_write_tool passthrough, mocking only the LLM turn."""

    @staticmethod
    def _executor(job_dir: Path, write_on: set[int]) -> SimpleNamespace:
        from openscientist.agent.base import IterationResult
        from openscientist.prompts.omp import OMP_FRAGMENTS

        calls = {"n": 0}
        prompts: list[str] = []

        async def run(prompt: str, *, reset_session: bool = False) -> IterationResult:
            calls["n"] += 1
            prompts.append(prompt)
            if calls["n"] in write_on:
                (job_dir / "final_report.md").write_text(
                    "# Final Report\n\n" + "body " * 60, encoding="utf-8"
                )
            return IterationResult(
                outcome=TurnOutcome.COMPLETED,
                output="printed, not written",
                tool_calls=1,
                transcript=[],
            )

        return SimpleNamespace(
            run_iteration=run,
            file_write_tool="Write",
            skills_subdir=None,
            calls=calls,
            prompts=prompts,
            model_profile=SimpleNamespace(context_window_tokens=131072),
            prompt_fragments=lambda: OMP_FRAGMENTS,
        )

    @pytest.mark.asyncio
    async def test_succeeds_when_model_writes_on_first_attempt(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.report import _run_report_turn

        ex = self._executor(tmp_path, {1})
        _, ok = await _run_report_turn(ex, tmp_path, "Q?", KnowledgeState("j", "Q?", 3), None)  # type: ignore[arg-type]
        assert ok is True
        assert ex.calls["n"] == 1
        assert (tmp_path / "final_report.md").read_text().startswith("# Final Report")

    @pytest.mark.asyncio
    async def test_recovers_when_model_writes_on_retry(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.report import _run_report_turn

        ex = self._executor(tmp_path, {2})  # writes only on the second attempt
        _, ok = await _run_report_turn(ex, tmp_path, "Q?", KnowledgeState("j", "Q?", 3), None)  # type: ignore[arg-type]
        assert ok is True
        assert ex.calls["n"] == 2
        assert all("`mcp__openscientist_tools_find_drawings`" in prompt for prompt in ex.prompts)

    @pytest.mark.asyncio
    async def test_fails_when_file_never_written(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.report import _MAX_REPORT_ATTEMPTS, _run_report_turn

        ex = self._executor(tmp_path, set())  # never writes
        _, ok = await _run_report_turn(ex, tmp_path, "Q?", KnowledgeState("j", "Q?", 3), None)  # type: ignore[arg-type]
        assert ok is False
        assert ex.calls["n"] == _MAX_REPORT_ATTEMPTS

    @pytest.mark.asyncio
    async def test_stale_report_is_not_accepted(self, tmp_path: Path):
        # A leftover report from a prior run must not pass as this turn's output.
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.report import _run_report_turn

        (tmp_path / "final_report.md").write_text("stale prior report", encoding="utf-8")
        ex = self._executor(tmp_path, set())  # model never writes a fresh one
        _, ok = await _run_report_turn(ex, tmp_path, "Q?", KnowledgeState("j", "Q?", 3), None)  # type: ignore[arg-type]
        assert ok is False

    @staticmethod
    def _shipped_report_rules():
        from openscientist.database.models import Skill
        from openscientist.skill_ingestion import SkillParser

        repo_root = Path(__file__).resolve().parent.parent
        parsed = SkillParser().parse_file(
            repo_root / "skills" / "workflow" / "report-rules" / "SKILL.md"
        )
        return Skill(
            name=parsed.name,
            slug=parsed.slug,
            category=parsed.category,
            description=parsed.description,
            content=parsed.content,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skills_subdir", [".claude/skills", ".omp/skills"])
    async def test_report_rules_skill_in_the_job_ends_the_report_prompt(
        self, tmp_path: Path, skills_subdir: str
    ):
        from openscientist.agent.base import AbstractAgent
        from openscientist.agent.claude_code_agent import ClaudeCodeAgent
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.report import _run_report_turn

        skill = self._shipped_report_rules()
        writer = SimpleNamespace(prompt_fragments=lambda: SimpleNamespace(mcp_tool_prefix=""))
        write = (
            ClaudeCodeAgent._write_skill
            if skills_subdir == ".claude/skills"
            else AbstractAgent._write_skill
        )
        write(writer, tmp_path / skills_subdir, skill)  # type: ignore[arg-type]

        ex = self._executor(tmp_path, {1})
        ex.skills_subdir = skills_subdir
        _, ok = await _run_report_turn(ex, tmp_path, "Q?", KnowledgeState("j", "Q?", 3), None)  # type: ignore[arg-type]

        assert ok is True
        assert skill.content.startswith("## Verdicts and supported claims")
        assert ex.prompts[0].rstrip().endswith(skill.content)
        # Only the body is appended, not the file's header or frontmatter.
        assert skill.description not in ex.prompts[0]

    @pytest.mark.asyncio
    async def test_job_without_report_rules_skill_keeps_the_prompt(self, tmp_path: Path):
        from openscientist.knowledge_state import KnowledgeState
        from openscientist.orchestrator.iteration import build_report_prompt
        from openscientist.orchestrator.report import _run_report_turn

        ks = KnowledgeState("j", "Q?", 3)
        ex = self._executor(tmp_path, {1})
        ex.skills_subdir = ".claude/skills"
        (tmp_path / ".claude" / "skills").mkdir(parents=True)
        _, ok = await _run_report_turn(ex, tmp_path, "Q?", ks, None)  # type: ignore[arg-type]

        assert ok is True
        assert ex.prompts[0] == build_report_prompt(
            "Q?",
            ks,
            job_dir=tmp_path,
            context_window_tokens=131072,
            tool_prefix=ex.prompt_fragments().mcp_tool_prefix,
        )


class TestTurnOutcomePolicy:
    """The discovery loop interprets a turn's outcome: FAILED aborts the run,
    TIMED_OUT advances but is recorded, COMPLETED proceeds."""

    @staticmethod
    def _result(outcome: TurnOutcome, tool_calls: int = 0):
        from openscientist.agent.base import IterationResult

        return IterationResult(
            outcome=outcome,
            output="",
            tool_calls=tool_calls,
            transcript=[],
            error="boom" if outcome is TurnOutcome.FAILED else "",
        )

    async def test_failed_turn_aborts_the_run(self):
        from openscientist.orchestrator.discovery import _check_turn_outcome

        with pytest.raises(RuntimeError, match="Iteration 3 failed"):
            await _check_turn_outcome(self._result(TurnOutcome.FAILED), 3, str(uuid4()))

    async def test_timed_out_turn_advances(self):
        from openscientist.orchestrator.discovery import _check_turn_outcome

        # Must NOT raise: a wall-clock timeout advances the loop (work before the
        # cut is persisted), unlike a failure.
        await _check_turn_outcome(
            self._result(TurnOutcome.TIMED_OUT, tool_calls=2), 2, str(uuid4())
        )

    async def test_completed_turn_advances(self):
        from openscientist.orchestrator.discovery import _check_turn_outcome

        await _check_turn_outcome(self._result(TurnOutcome.COMPLETED), 1, str(uuid4()))

    def test_append_log_records_timeout(self, tmp_path: Path):
        from openscientist.orchestrator.discovery import _append_log

        log = tmp_path / "log.txt"
        _append_log(log, 2, "prompt", "output", 0, write=True, timed_out=True)
        assert "Timed out: yes" in log.read_text()

    def test_append_log_omits_timeout_line_when_not_timed_out(self, tmp_path: Path):
        from openscientist.orchestrator.discovery import _append_log

        log = tmp_path / "log.txt"
        _append_log(log, 1, "prompt", "output", 1, write=True)
        assert "Timed out" not in log.read_text()

    def test_artifacts_record_timeout_from_outcome(self, tmp_path: Path):
        from openscientist.orchestrator.discovery import _append_iteration_artifacts

        provenance = tmp_path / "prov"
        provenance.mkdir()
        log = tmp_path / "log.txt"
        _append_iteration_artifacts(
            provenance_dir=provenance,
            log_file=log,
            iteration=4,
            prompt="p",
            result=self._result(TurnOutcome.TIMED_OUT),
            overwrite_log=True,
        )
        assert "Timed out: yes" in log.read_text()
