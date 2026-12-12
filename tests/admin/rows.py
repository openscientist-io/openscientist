"""Real jobs, spend, model calls and code runs for the admin usage tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.usage import Usage, load_usage
from openscientist.admin_settings import AdminSettingsValues
from openscientist.database.models import (
    AnalysisLog,
    APIKey,
    CostRecord,
    Job,
    LlmCallTiming,
    User,
)

NOW = datetime(2026, 12, 4, 8, 0, tzinfo=UTC)
WINDOW = timedelta(hours=24)

ADMIN = AdminSettingsValues(
    max_job_cost_usd=5.0,
    max_project_spend_month_usd=None,
    max_project_spend_24h_usd=None,
    warn_project_spend_24h_usd=None,
    agent_cpu=2.0,
    executor_cpu=0.5,
    agent_memory_mib=8192,
    executor_memory_mib=1024,
    agent_timeout_seconds=14400,
    executor_timeout_seconds=120,
    max_file_size_mb=1000,
    max_concurrent_jobs=2,
    max_iterations=5,
    scheduler_window_hours=24.0,
    airgapped=False,
    airgap_locked=False,
    session_duration_days=30,
    updated_at=NOW,
    updated_by=None,
)


def at(hours: float) -> datetime:
    """``hours`` before ``NOW``."""
    return NOW - timedelta(hours=hours)


async def user(session: AsyncSession, name: str) -> User:
    account = User(email=f"{name}-{uuid4().hex[:8]}@usage.test", name=name)
    session.add(account)
    await session.flush()
    return account


async def job(
    session: AsyncSession,
    owner: User,
    *,
    created: datetime,
    started: datetime | None = None,
    ended: datetime | None = None,
    status: str = "completed",
    iterations: int = 5,
    error: str | None = None,
    stop_note: str | None = None,
) -> Job:
    row = Job(
        owner_id=owner.id,
        research_question="Usage hint test question",
        status=status,
        created_at=created,
        started_at=started,
        ended_at=ended,
        current_iteration=iterations,
        max_iterations=5,
        error_message=error,
        stop_note=stop_note,
        cancellation_reason="Cancelled by user" if status == "cancelled" else None,
    )
    session.add(row)
    await session.flush()
    return row


async def spend(session: AsyncSession, of: Job, *, when: datetime, usd: float) -> None:
    session.add(
        CostRecord(
            job_id=of.id,
            user_id=of.owner_id,
            model_profile_id="default",
            operation_type="llm",
            provider="anthropic",
            model="claude",
            input_tokens=1,
            output_tokens=1,
            cost_usd=usd,
            created_at=when,
        )
    )
    await session.flush()


async def code_run(
    session: AsyncSession, of: Job, *, when: datetime, seconds: float, success: bool
) -> None:
    session.add(
        AnalysisLog(
            job_id=of.id,
            iteration=1,
            step_number=1,
            action_type="execute_code",
            description="run",
            duration_seconds=seconds,
            success=success,
            created_at=when,
        )
    )
    await session.flush()


async def model_call(
    session: AsyncSession, of: Job, *, when: datetime, first_event: float, duration: float
) -> None:
    session.add(
        LlmCallTiming(
            job_id=of.id,
            run_kind="discovery",
            model="claude",
            streamed=True,
            status_code=200,
            first_event_seconds=first_event,
            longest_event_gap_seconds=first_event,
            duration_seconds=duration,
            ended="complete",
            created_at=when,
        )
    )
    await session.flush()


async def api_key(session: AsyncSession, owner_id: UUID, *, last_used: datetime) -> None:
    session.add(
        APIKey(user_id=owner_id, name="script", key_hash=uuid4().hex, last_used_at=last_used)
    )
    await session.flush()


async def usage(session: AsyncSession, settings: AdminSettingsValues = ADMIN) -> Usage:
    return await load_usage(
        session,
        now=NOW,
        window=WINDOW,
        executor_timeout_seconds=settings.executor_timeout_seconds,
    )
