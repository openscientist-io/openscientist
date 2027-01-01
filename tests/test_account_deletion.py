"""Deleting an account removes everything the user owns and nothing of other users."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist.auth.account import AdministratorAccountError, delete_account
from openscientist.database.models import (
    Administrator,
    APIKey,
    CostRecord,
    Job,
    JobShare,
    User,
    UserFeedback,
)
from openscientist.job_manager import JobManager
from openscientist.webapp_components.pages.admin import delete_user
from tests.db_outage import Forwarder


@dataclass
class _Accounts:
    leaving: UUID
    staying: UUID
    leaving_jobs: list[UUID]
    staying_job: UUID
    cost_record: UUID


@pytest_asyncio.fixture
async def accounts(database: Forwarder, test_engine: AsyncEngine) -> AsyncIterator[_Accounts]:
    """A user with an active and an ended job, a key, feedback and a cost, and
    another user who shares a job with them."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        leaving = User(email=f"leaving-{uuid4().hex}@account.test", name="Leaving")
        staying = User(email=f"staying-{uuid4().hex}@account.test", name="Staying")
        db.add_all([leaving, staying])
        await db.flush()
        active = Job(owner_id=leaving.id, research_question="Active?", status="pending")
        ended = Job(owner_id=leaving.id, research_question="Ended?", status="completed")
        kept = Job(owner_id=staying.id, research_question="Kept?", status="completed")
        db.add_all([active, ended, kept])
        await db.flush()
        cost = CostRecord(
            job_id=ended.id,
            user_id=leaving.id,
            operation_type="discovery",
            provider="vllm",
            model="m",
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            reasoning_tokens=0,
            cost_usd=0.0,
        )
        db.add_all(
            [
                cost,
                APIKey(user_id=leaving.id, name="script", key_hash=uuid4().hex),
                UserFeedback(user_id=leaving.id, message="Bye, I am leaving the lab"),
                JobShare(job_id=kept.id, shared_with_user_id=leaving.id, permission_level="view"),
            ]
        )
        await db.commit()
    yield _Accounts(leaving.id, staying.id, [active.id, ended.id], kept.id, cost.id)
    async with AsyncSession(test_engine) as db:
        await db.execute(delete(CostRecord).where(CostRecord.id == cost.id))
        await db.execute(delete(Job).where(Job.id.in_([active.id, ended.id, kept.id])))
        await db.execute(delete(UserFeedback).where(UserFeedback.user_id == leaving.id))
        await db.execute(delete(User).where(User.id.in_([leaving.id, staying.id])))
        await db.commit()


@pytest.mark.asyncio
async def test_deleting_an_account_removes_what_the_user_owns(
    accounts: _Accounts, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    for job_id in [*accounts.leaving_jobs, accounts.staying_job]:
        (tmp_path / str(job_id)).mkdir()

    with patch.object(manager, "_run_job"):
        await delete_account(accounts.leaving, manager)

    async with AsyncSession(test_engine) as db:
        assert await db.get(User, accounts.leaving) is None
        assert await db.get(User, accounts.staying) is not None
        remaining_jobs = (
            await db.scalars(
                select(Job.id).where(Job.id.in_([*accounts.leaving_jobs, accounts.staying_job]))
            )
        ).all()
        assert remaining_jobs == [accounts.staying_job]
        assert (
            await db.scalars(select(APIKey).where(APIKey.user_id == accounts.leaving))
        ).all() == []
        assert (
            await db.scalars(select(UserFeedback).where(UserFeedback.user_id == accounts.leaving))
        ).all() == []
        assert (
            await db.scalars(select(JobShare).where(JobShare.job_id == accounts.staying_job))
        ).all() == []
        cost = await db.get(CostRecord, accounts.cost_record)
        assert cost is not None
        assert (cost.user_id, cost.job_id) == (None, None)
    assert sorted(path.name for path in tmp_path.iterdir()) == [str(accounts.staying_job)]


@pytest.mark.asyncio
async def test_an_admin_deleting_a_user_deletes_their_jobs_and_keeps_their_feedback(
    accounts: _Accounts, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    for job_id in [*accounts.leaving_jobs, accounts.staying_job]:
        (tmp_path / str(job_id)).mkdir()
    async with AsyncSession(test_engine) as db:
        feedback_id = await db.scalar(
            select(UserFeedback.id).where(UserFeedback.user_id == accounts.leaving)
        )

    try:
        async with AsyncSession(test_engine) as session:
            with patch.object(manager, "_run_job"):
                assert await delete_user(session, accounts.leaving, manager) == (
                    True,
                    "User deleted successfully",
                )

        async with AsyncSession(test_engine) as db:
            assert await db.get(User, accounts.leaving) is None
            for job_id in accounts.leaving_jobs:
                assert await db.get(Job, job_id) is None
            assert await db.get(Job, accounts.staying_job) is not None
            feedback = await db.get_one(UserFeedback, feedback_id)
            assert feedback.user_id is None
            assert (await db.get_one(CostRecord, accounts.cost_record)).job_id is None
        assert [path.name for path in tmp_path.iterdir()] == [str(accounts.staying_job)]
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(UserFeedback).where(UserFeedback.id == feedback_id))
            await db.commit()


@pytest.mark.asyncio
async def test_an_admin_deleting_an_administrator_is_refused_and_keeps_their_jobs(
    accounts: _Accounts, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(Administrator(user_id=accounts.leaving))
        await db.commit()

    async with AsyncSession(test_engine) as session:
        assert await delete_user(session, accounts.leaving, JobManager(jobs_dir=tmp_path)) == (
            False,
            "Remove an administrator's admin rights before deleting their account",
        )

    async with AsyncSession(test_engine) as db:
        assert await db.get(User, accounts.leaving) is not None
        for job_id in accounts.leaving_jobs:
            assert await db.get(Job, job_id) is not None


@pytest.mark.asyncio
async def test_an_administrator_cannot_delete_their_own_account(
    accounts: _Accounts, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    async with AsyncSession(test_engine) as db:
        db.add(Administrator(user_id=accounts.leaving))
        await db.commit()
    manager = JobManager(jobs_dir=tmp_path)

    with pytest.raises(AdministratorAccountError):
        await delete_account(accounts.leaving, manager)

    async with AsyncSession(test_engine) as db:
        assert await db.get(User, accounts.leaving) is not None
        owned = (await db.scalars(select(Job.id).where(Job.owner_id == accounts.leaving))).all()
        assert sorted(owned) == sorted(accounts.leaving_jobs)


@pytest.mark.asyncio
async def test_a_job_created_during_the_deletion_is_deleted_too(
    accounts: _Accounts, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    delete_job = manager.delete_job
    created: list[UUID] = []

    async def delete_while_a_job_is_created(job_id: str) -> None:
        await delete_job(job_id)
        if created:
            return
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            late = Job(owner_id=accounts.leaving, research_question="Late?", status="completed")
            db.add(late)
            await db.commit()
        created.append(late.id)

    try:
        with (
            patch.object(manager, "_run_job"),
            patch.object(manager, "delete_job", side_effect=delete_while_a_job_is_created),
        ):
            await delete_account(accounts.leaving, manager)

        async with AsyncSession(test_engine) as db:
            assert await db.get(User, accounts.leaving) is None
            assert await db.get(Job, created[0]) is None
    finally:
        async with AsyncSession(test_engine) as db:
            await db.execute(delete(Job).where(Job.id.in_(created)))
            await db.commit()


@pytest.mark.asyncio
async def test_a_second_confirmation_finds_the_account_gone_and_leaves_others(
    accounts: _Accounts, test_engine: AsyncEngine, tmp_path: Path
) -> None:
    manager = JobManager(jobs_dir=tmp_path)
    with patch.object(manager, "_run_job"):
        await delete_account(accounts.leaving, manager)
        await delete_account(accounts.leaving, manager)

    async with AsyncSession(test_engine) as db:
        assert await db.get(User, accounts.staying) is not None
        assert await db.get(Job, accounts.staying_job) is not None
