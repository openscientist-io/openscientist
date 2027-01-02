"""A real job row bound to the tools' `STATE.job_id`, for in-process tool tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from openscientist.database import async_session_local
from openscientist.database.models.job import Job
from openscientist_tools.state import STATE


@asynccontextmanager
async def bound_job(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[UUID, None]:
    """A pending job in its first iteration, deleted with everything it
    recorded on exit."""
    job_id = uuid4()
    async with async_session_local() as setup:
        setup.add(
            Job(
                id=job_id,
                research_question="tool test",
                llm_provider="mock",
                llm_config={"model": "mock-model-v1"},
                status="pending",
                current_iteration=1,
            )
        )
        await setup.commit()
    monkeypatch.setattr(STATE, "job_id", str(job_id))
    try:
        yield job_id
    finally:
        async with async_session_local() as cleanup:
            await cleanup.execute(delete(Job).where(Job.id == job_id))
            await cleanup.commit()
