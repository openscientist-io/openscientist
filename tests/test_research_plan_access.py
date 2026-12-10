"""Who may hang a job under a plan job, and who reads and writes a research plan.

The owner launches runs under their own plan job and edits the plan. A share
reads it. The plan job's container writes the proposal and nothing else.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.database.models import Job, JobShare, ResearchPlan, User
from openscientist.database.rls import set_current_user
from tests.helpers import enable_rls
from tests.test_agent_role import _connect, _job_login

_CATALOG = {"agents": [{"key": "generalist"}]}
_PROPOSED = {"title": "Proposed"}


@dataclass(frozen=True)
class _Plans:
    owner: User
    reader: User
    stranger: User
    plan_job: Job
    strangers_plan_job: Job


@pytest_asyncio.fixture
async def plans(db_session: AsyncSession) -> _Plans:
    """A plan job with its plan, shared with a reader, and a stranger's plan job."""
    owner, reader, stranger = (
        User(email=f"{name}-{uuid4().hex}@plans.test", name=name, is_approved=True)
        for name in ("Owner", "Reader", "Stranger")
    )
    db_session.add_all([owner, reader, stranger])
    await db_session.flush()
    plan_job = Job(owner_id=owner.id, research_question="Goal", kind="plan", is_public=True)
    strangers_plan_job = Job(owner_id=stranger.id, research_question="Other goal", kind="plan")
    db_session.add_all([plan_job, strangers_plan_job])
    await db_session.flush()
    db_session.add_all(
        [
            ResearchPlan(job_id=plan_job.id, catalog=_CATALOG, proposed=_PROPOSED),
            ResearchPlan(job_id=strangers_plan_job.id, catalog=_CATALOG),
            JobShare(job_id=plan_job.id, shared_with_user_id=reader.id, permission_level="edit"),
        ]
    )
    await db_session.flush()
    return _Plans(owner, reader, stranger, plan_job, strangers_plan_job)


async def _visible_plans(db_session: AsyncSession, user: User) -> set[UUID]:
    await set_current_user(db_session, user.id)
    return set((await db_session.execute(select(ResearchPlan.job_id))).scalars())


@pytest.mark.asyncio
async def test_a_run_hangs_only_under_a_plan_job_its_owner_owns(
    db_session: AsyncSession, plans: _Plans
) -> None:
    await enable_rls(db_session)
    await set_current_user(db_session, plans.owner.id)

    run = Job(owner_id=plans.owner.id, research_question="Run", parent_job_id=plans.plan_job.id)
    db_session.add(run)
    await db_session.flush()
    assert run.kind == "discovery"

    with pytest.raises(DBAPIError, match="jobs_insert_parent_owned"):
        async with db_session.begin_nested():
            db_session.add(
                Job(
                    owner_id=plans.owner.id,
                    research_question="Planted",
                    parent_job_id=plans.strangers_plan_job.id,
                )
            )
            await db_session.flush()

    # An edit share may change the job, but may not launch runs under it.
    await set_current_user(db_session, plans.reader.id)
    with pytest.raises(DBAPIError, match="jobs_insert_parent_owned"):
        async with db_session.begin_nested():
            db_session.add(
                Job(
                    owner_id=plans.reader.id,
                    research_question="Not mine to extend",
                    parent_job_id=plans.plan_job.id,
                )
            )
            await db_session.flush()


@pytest.mark.asyncio
async def test_a_job_is_a_discovery_or_a_plan(db_session: AsyncSession, plans: _Plans) -> None:
    with pytest.raises(IntegrityError, match="ck_jobs_kind"):
        async with db_session.begin_nested():
            db_session.add(Job(owner_id=plans.owner.id, research_question="?", kind="swarm"))
            await db_session.flush()


@pytest.mark.asyncio
async def test_deleting_a_plan_job_keeps_its_runs_and_drops_its_plan(
    db_session: AsyncSession, plans: _Plans
) -> None:
    run = Job(owner_id=plans.owner.id, research_question="Run", parent_job_id=plans.plan_job.id)
    db_session.add(run)
    await db_session.flush()

    await db_session.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": plans.plan_job.id})

    await db_session.refresh(run)
    assert run.parent_job_id is None
    remaining = set((await db_session.execute(select(ResearchPlan.job_id))).scalars())
    assert plans.plan_job.id not in remaining


@pytest.mark.asyncio
async def test_the_owner_and_a_share_read_the_plan_and_nobody_else(
    db_session: AsyncSession, plans: _Plans
) -> None:
    await enable_rls(db_session)

    assert await _visible_plans(db_session, plans.owner) == {plans.plan_job.id}
    assert await _visible_plans(db_session, plans.reader) == {plans.plan_job.id}
    # The plan job is public, which opens its log and not its plan.
    assert await _visible_plans(db_session, plans.stranger) == {plans.strangers_plan_job.id}


@pytest.mark.asyncio
async def test_the_owner_edits_the_plan_and_cannot_rewrite_what_osai_proposed(
    db_session: AsyncSession, plans: _Plans
) -> None:
    job_id = plans.plan_job.id
    await enable_rls(db_session)
    await set_current_user(db_session, plans.owner.id)

    plan = (
        await db_session.execute(select(ResearchPlan).where(ResearchPlan.job_id == job_id))
    ).scalar_one()
    plan.edited = {"title": "Edited"}
    await db_session.flush()

    for column in ("proposed", "catalog"):
        with pytest.raises(DBAPIError, match="permission denied for table research_plans"):
            async with db_session.begin_nested():
                await db_session.execute(
                    text(f"UPDATE research_plans SET {column} = '{{}}' WHERE job_id = :id"),
                    {"id": job_id},
                )
    with pytest.raises(DBAPIError, match="permission denied for table research_plans"):
        async with db_session.begin_nested():
            await db_session.execute(
                text("DELETE FROM research_plans WHERE job_id = :id"), {"id": job_id}
            )

    # A share reads the plan, so its update reaches no row.
    await set_current_user(db_session, plans.reader.id)
    await db_session.execute(
        text("UPDATE research_plans SET edited = '{}' WHERE job_id = :id"), {"id": job_id}
    )
    await set_current_user(db_session, plans.owner.id)
    await db_session.refresh(plan)
    assert plan.edited == {"title": "Edited"}
    assert plan.proposed == _PROPOSED


@pytest.mark.asyncio
async def test_a_user_adds_a_plan_only_to_their_own_job(
    db_session: AsyncSession, plans: _Plans
) -> None:
    shared = Job(owner_id=plans.owner.id, research_question="Second goal", kind="plan")
    db_session.add(shared)
    await db_session.flush()
    db_session.add(
        JobShare(job_id=shared.id, shared_with_user_id=plans.reader.id, permission_level="edit")
    )
    await db_session.flush()
    await enable_rls(db_session)

    await set_current_user(db_session, plans.reader.id)
    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with db_session.begin_nested():
            db_session.add(ResearchPlan(job_id=shared.id, catalog=_CATALOG))
            await db_session.flush()

    await set_current_user(db_session, plans.owner.id)
    db_session.add(ResearchPlan(job_id=shared.id, catalog=_CATALOG))
    await db_session.flush()


@pytest_asyncio.fixture
async def committed_plan_jobs(
    test_engine: AsyncEngine,
) -> AsyncGenerator[tuple[UUID, UUID], None]:
    """Two plan jobs with a plan each, committed so a job login sees them."""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        own = Job(research_question="Own goal", kind="plan")
        other = Job(research_question="Other goal", kind="plan")
        session.add_all([own, other])
        await session.flush()
        session.add_all(
            [
                ResearchPlan(job_id=own.id, catalog=_CATALOG),
                ResearchPlan(job_id=other.id, catalog=_CATALOG),
            ]
        )
        await session.commit()
        ids = (own.id, other.id)
    yield ids
    async with test_engine.begin() as conn:
        await conn.execute(text("DELETE FROM jobs WHERE id = ANY(:ids)"), {"ids": list(ids)})


@pytest.mark.asyncio
async def test_a_plan_jobs_container_writes_its_own_proposal_and_nothing_else(
    test_engine: AsyncEngine, test_database_url: str, committed_plan_jobs: tuple[UUID, UUID]
) -> None:
    own, other = committed_plan_jobs
    async with _job_login(test_engine, test_database_url, own) as login_url:
        login = await _connect(login_url)
        try:
            assert {
                row["job_id"] for row in await login.fetch("SELECT job_id FROM research_plans")
            } == {own}

            updated = await login.execute(
                'UPDATE research_plans SET proposed = \'{"title": "Mine"}\' WHERE job_id = $1', own
            )
            assert updated == "UPDATE 1"
            elsewhere = await login.execute(
                "UPDATE research_plans SET proposed = '{}' WHERE job_id = $1", other
            )
            assert elsewhere == "UPDATE 0"

            for statement in (
                "UPDATE research_plans SET catalog = '{}'",
                "UPDATE research_plans SET edited = '{}'",
                "DELETE FROM research_plans",
            ):
                with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                    await login.execute(statement)
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await login.execute(
                    "INSERT INTO research_plans (job_id, catalog) VALUES ($1, '{}')", own
                )
            for column in ("kind", "parent_job_id", "brief"):
                with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                    await login.execute(f"UPDATE jobs SET {column} = NULL WHERE id = $1", own)
        finally:
            await login.close()

    async with test_engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT job_id, proposed FROM research_plans WHERE job_id = ANY(:ids)"),
            {"ids": [own, other]},
        )
        stored = {row.job_id: row.proposed for row in rows}
    assert stored == {own: {"title": "Mine"}, other: None}
