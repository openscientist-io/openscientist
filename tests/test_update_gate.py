"""The web's side of an update: holding the queue, waiting for quiet, handing over."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openscientist.admin_settings import AdminSettingsValues
from openscientist.job_manager import JobManager
from openscientist.update_gate import StartedJobs, UpdateGate, run_update_watch
from openscientist.update_handoff import (
    REQUEST_ACK_SECONDS,
    Phase,
    UpdateFolder,
    UpdateStatus,
)

_START = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
_WAIT = timedelta(hours=24)


class _Clock:
    def __init__(self) -> None:
        self.now = _START

    def __call__(self) -> datetime:
        return self.now


def _gate(tmp_path: Path) -> tuple[UpdateGate, _Clock]:
    folder = UpdateFolder(tmp_path)
    folder.request_dir.mkdir()
    clock = _Clock()
    return UpdateGate(folder, clock=clock), clock


def _jobs(busy: int, awaiting_feedback: int = 0) -> Callable[[], Awaitable[StartedJobs]]:
    async def started() -> StartedJobs:
        return StartedJobs(busy=busy, awaiting_feedback=awaiting_feedback)

    return started


def _status(gate: UpdateGate, phase: Phase, request_id: str | None = None) -> None:
    request = gate.folder.read_request()
    assert request is not None
    gate.folder.write_status(
        UpdateStatus(request_id or request.id, request.tag, phase, "", "", _START)
    )


def test_nothing_pending_holds_nothing(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    assert gate.held_for() is None


def test_a_wait_and_an_unfinished_request_hold_the_queue(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    assert gate.update_when_quiet("v0.3.0", "ada@lab.org") is True
    assert gate.held_for() == "v0.3.0"

    gate.cancel_wait()
    assert gate.held_for() is None

    assert gate.update_now("v0.3.0", "ada@lab.org") is True
    assert gate.held_for() == "v0.3.0"
    _status(gate, Phase.DEPLOYING)
    assert gate.held_for() == "v0.3.0"
    _status(gate, Phase.FAILED)
    assert gate.held_for() is None


def test_an_outcome_for_an_older_request_still_holds(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    gate.update_now("v0.3.0", "ada@lab.org")
    _status(gate, Phase.SUCCEEDED, request_id="older")
    assert gate.held_for() == "v0.3.0"


def test_a_second_admin_cannot_start_another_update(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    assert gate.update_now("v0.3.0", "ada@lab.org") is True
    assert gate.update_now("v0.4.0", "bob@lab.org") is False
    assert gate.update_when_quiet("v0.4.0", "bob@lab.org") is False
    request = gate.folder.read_request()
    assert request is not None and request.requested_by == "ada@lab.org"


async def test_a_running_job_keeps_the_wait(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    gate.update_when_quiet("v0.3.0", "ada@lab.org")

    assert await gate.tick(_jobs(busy=1), _WAIT, airgapped=False) is False
    assert gate.folder.read_waiting() is not None
    assert gate.folder.read_request() is None


async def test_quiet_hands_the_request_over(tmp_path: Path) -> None:
    gate, clock = _gate(tmp_path)
    gate.update_when_quiet("v0.3.0", "ada@lab.org")
    clock.now = _START + timedelta(hours=3)

    assert await gate.tick(_jobs(busy=0), _WAIT, airgapped=False) is False
    assert gate.folder.read_waiting() is None
    request = gate.folder.read_request()
    assert request is not None
    assert (request.tag, request.requested_by, request.requested_at) == (
        "v0.3.0",
        "ada@lab.org",
        clock.now,
    )
    assert gate.held_for() == "v0.3.0"


@pytest.mark.parametrize(("elapsed", "handed"), [(timedelta(hours=23), False), (_WAIT, True)])
async def test_jobs_awaiting_feedback_hold_the_wait_up_to_the_bound(
    tmp_path: Path, elapsed: timedelta, handed: bool
) -> None:
    gate, clock = _gate(tmp_path)
    gate.update_when_quiet("v0.3.0", "ada@lab.org")
    clock.now = _START + elapsed

    await gate.tick(_jobs(busy=0, awaiting_feedback=2), _WAIT, airgapped=False)
    assert (gate.folder.read_request() is not None) is handed
    assert (gate.folder.read_waiting() is None) is handed


async def test_air_gap_drops_the_wait_and_releases_the_queue(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    gate.update_when_quiet("v0.3.0", "ada@lab.org")

    assert await gate.tick(_jobs(busy=0), _WAIT, airgapped=True) is True
    assert gate.folder.read_waiting() is None
    assert gate.folder.read_request() is None
    assert gate.held_for() is None


async def test_a_silent_updater_releases_the_queue_with_a_notice(tmp_path: Path) -> None:
    gate, clock = _gate(tmp_path)
    gate.update_now("v0.3.0", "ada@lab.org")

    clock.now = _START + timedelta(seconds=REQUEST_ACK_SECONDS)
    assert await gate.tick(_jobs(busy=0), _WAIT, airgapped=False) is False
    assert gate.notice is None

    clock.now = _START + timedelta(seconds=REQUEST_ACK_SECONDS + 1)
    assert await gate.tick(_jobs(busy=0), _WAIT, airgapped=False) is True
    assert gate.folder.read_request() is None
    assert gate.notice == "The updater did not answer the request to update to v0.3.0."


async def test_an_acknowledged_request_waits_past_the_bound(tmp_path: Path) -> None:
    gate, clock = _gate(tmp_path)
    gate.update_now("v0.3.0", "ada@lab.org")
    _status(gate, Phase.DEPLOYING)
    clock.now = _START + timedelta(minutes=30)

    assert await gate.tick(_jobs(busy=0), _WAIT, airgapped=False) is False
    assert gate.folder.read_request() is not None


async def test_an_outcome_ends_the_request_and_releases_the_queue(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    gate.update_now("v0.3.0", "ada@lab.org")
    gate.notice = "An older notice"
    _status(gate, Phase.SUCCEEDED)

    assert await gate.tick(_jobs(busy=0), _WAIT, airgapped=False) is True
    assert gate.folder.read_request() is None
    assert gate.notice is None
    status = gate.folder.read_status()
    assert status is not None and status.phase is Phase.SUCCEEDED


def test_immediate_update_cannot_override_a_wait(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    assert gate.update_when_quiet("v0.3.0", "ada@lab.org")
    waiting = gate.folder.read_waiting()

    assert gate.update_now("v0.4.0", "bob@lab.org") is False
    assert gate.folder.read_waiting() == waiting
    assert gate.folder.read_request() is None
    assert gate.held_for() == "v0.3.0"


async def test_idle_tick_does_not_release_the_queue(tmp_path: Path) -> None:
    gate, _ = _gate(tmp_path)
    started = AsyncMock()

    assert await gate.tick(started, _WAIT, airgapped=False) is False
    started.assert_not_awaited()
    assert gate.notice is None


@pytest.mark.parametrize("initial_failure", [False, True])
async def test_watch_resumes_queue_after_update_and_survives_settings_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, initial_failure: bool
) -> None:
    gate, _ = _gate(tmp_path)
    assert gate.update_now("v0.3.0", "ada@lab.org")
    _status(gate, Phase.SUCCEEDED)
    manager = MagicMock(spec=JobManager)
    manager.update_gate = gate
    settings = AdminSettingsValues(
        max_job_cost_usd=None,
        max_project_spend_month_usd=None,
        max_project_spend_24h_usd=None,
        warn_project_spend_24h_usd=None,
        agent_cpu=1,
        executor_cpu=1,
        agent_memory_mib=1024,
        executor_memory_mib=1024,
        agent_timeout_seconds=60,
        executor_timeout_seconds=60,
        max_file_size_mb=100,
        max_concurrent_jobs=1,
        max_iterations=10,
        scheduler_window_hours=24,
        airgapped=False,
        airgap_locked=False,
        session_duration_days=7,
        updated_at=_START,
        updated_by=None,
    )
    outcomes = [OSError("settings unavailable"), settings] if initial_failure else [settings] * 2
    with (
        patch(
            "openscientist.update_gate.current_admin_settings",
            new=AsyncMock(side_effect=outcomes),
        ),
        patch(
            "openscientist.update_gate.asyncio.sleep",
            new=AsyncMock(side_effect=[None, asyncio.CancelledError]),
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_update_watch(manager), timeout=2)

    manager.start_queued_jobs.assert_called_once_with()
    assert gate.folder.read_request() is None
    assert gate.held_for() is None
    if initial_failure:
        assert "Update watch failed: settings unavailable" in caplog.text
