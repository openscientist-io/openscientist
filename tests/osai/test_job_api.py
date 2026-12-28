"""The REST API tells a plan job from a discovery job, and a run from its plan."""

from __future__ import annotations

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import Job, User
from tests.helpers import enable_rls
from tests.test_job_public_visibility import _api_app


@pytest.mark.asyncio
async def test_the_api_names_a_jobs_kind_and_its_plan(
    db_session: AsyncSession, test_user: User
) -> None:
    plan_job = Job(owner_id=test_user.id, research_question="A goal", kind="plan")
    db_session.add(plan_job)
    await db_session.flush()
    run = Job(owner_id=test_user.id, research_question="A run", parent_job_id=plan_job.id)
    db_session.add(run)
    await db_session.commit()
    await enable_rls(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=_api_app(db_session, test_user)), base_url="http://test"
    ) as client:
        plan = (await client.get(f"/api/v1/jobs/{plan_job.id}")).json()
        launched = (await client.get(f"/api/v1/jobs/{run.id}")).json()
        listed = {item["id"]: item for item in (await client.get("/api/v1/jobs")).json()["jobs"]}

    assert (plan["kind"], plan["parent_job_id"]) == ("plan", None)
    assert (launched["kind"], launched["parent_job_id"]) == ("discovery", str(plan_job.id))
    assert listed[str(run.id)]["parent_job_id"] == str(plan_job.id)


@pytest.mark.asyncio
async def test_a_public_run_names_its_plan_only_to_who_can_open_the_plan(
    db_session: AsyncSession, test_user: User
) -> None:
    reader = User(email=f"reader-{uuid4().hex}@osai.test", name="Reader", is_approved=True)
    private_plan = Job(owner_id=test_user.id, research_question="A goal", kind="plan")
    public_plan = Job(
        owner_id=test_user.id, research_question="A goal", kind="plan", is_public=True
    )
    db_session.add_all([reader, private_plan, public_plan])
    await db_session.flush()
    runs = [
        Job(owner_id=test_user.id, research_question="A run", parent_job_id=plan.id, is_public=True)
        for plan in (private_plan, public_plan)
    ]
    db_session.add_all(runs)
    await db_session.commit()
    await enable_rls(db_session)

    async with AsyncClient(
        transport=ASGITransport(app=_api_app(db_session, reader)), base_url="http://test"
    ) as client:
        seen = [
            (await client.get(f"/api/v1/jobs/{run.id}")).json()["parent_job_id"] for run in runs
        ]

    assert seen == [None, str(public_plan.id)]
