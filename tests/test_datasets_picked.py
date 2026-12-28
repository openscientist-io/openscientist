"""Who sees a shared job whose datasets were picked, and what such a job refuses."""

from __future__ import annotations

from functools import partial
from uuid import UUID

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError

from openscientist.database.models import Hypothesis, Job, JobDataset, JobShare
from openscientist.database.session import get_admin_session, thread_safe_user_session
from openscientist.datasets import (
    datasets_lacking,
    delete_dataset,
    grant_dataset,
    record_job_datasets,
    revoke_dataset,
)
from tests import test_datasets
from tests.test_datasets import _People, _register, _unique

people = test_datasets.people


async def _shared_job(people: _People, access: str, recipient: UUID) -> UUID:
    """A job of Alice created under ``access``, shared with ``recipient``,
    holding one hypothesis and the datasets Alice holds."""
    async with get_admin_session() as session:
        job = Job(
            owner_id=people.alice,
            research_question="Which genes drive fibrosis?",
            dataset_access=access,
        )
        session.add(job)
        await session.flush()
        session.add(JobShare(job_id=job.id, shared_with_user_id=recipient, permission_level="edit"))
        session.add(Hypothesis(job_id=job.id, iteration=1, text="Fibrosis follows TGF-beta."))
        await session.commit()
    await record_job_datasets(job.id, people.alice)
    return job.id


async def _seen_by(user: UUID, job: UUID) -> tuple[int, int, int]:
    """How many of the job, its hypotheses and its dataset rows ``user`` reads."""
    async with thread_safe_user_session(user) as session:
        counts = []
        for model, column in (
            (Job, Job.id),
            (Hypothesis, Hypothesis.job_id),
            (JobDataset, JobDataset.job_id),
        ):
            counts.append(
                await session.scalar(select(func.count()).select_from(model).where(column == job))
            )
    return counts[0] or 0, counts[1] or 0, counts[2] or 0


async def _atlas_held_by_alice(people: _People) -> UUID:
    atlas = await _register(people, _unique("atlas"), _unique("atlas-v1"))
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.alice, people.admin)
    return atlas


@pytest.mark.asyncio
async def test_a_picked_job_hides_from_a_recipient_until_they_hold_its_datasets(
    people: _People,
) -> None:
    atlas = await _atlas_held_by_alice(people)
    job = await _shared_job(people, "picked", people.bob)

    assert await _seen_by(people.bob, job) == (0, 0, 0)
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.bob, people.admin)
    assert await _seen_by(people.bob, job) == (1, 1, 1)
    async with get_admin_session() as session:
        await revoke_dataset(session, atlas, people.bob)
    assert await _seen_by(people.bob, job) == (0, 0, 0)
    async with thread_safe_user_session(people.bob) as session:
        await session.execute(update(Job).where(Job.id == job).values(consensus_answer="Rewritten"))
        await session.commit()
    async with get_admin_session() as session:
        answer = await session.scalar(select(Job.consensus_answer).where(Job.id == job))
    assert answer is None


@pytest.mark.asyncio
async def test_an_all_granted_job_shows_to_a_recipient_without_its_datasets(
    people: _People,
) -> None:
    await _atlas_held_by_alice(people)
    job = await _shared_job(people, "all_granted", people.bob)

    assert await _seen_by(people.bob, job) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_picked_job_shows_to_its_owner_and_an_admin_without_grants(
    people: _People,
) -> None:
    atlas = await _atlas_held_by_alice(people)
    job = await _shared_job(people, "picked", people.admin)
    async with get_admin_session() as session:
        await revoke_dataset(session, atlas, people.alice)

    assert await _seen_by(people.alice, job) == (1, 1, 1)
    assert await _seen_by(people.admin, job) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_deleted_dataset_keeps_its_grants_deciding_who_sees_the_job(
    people: _People,
) -> None:
    atlas = await _atlas_held_by_alice(people)
    job = await _shared_job(people, "picked", people.bob)
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.bob, people.admin)
        await delete_dataset(session, atlas, people.admin)

    assert (await _seen_by(people.bob, job))[:2] == (1, 1)


@pytest.mark.asyncio
async def test_a_picked_job_without_datasets_shares_and_goes_public_freely(
    people: _People,
) -> None:
    job = await _shared_job(people, "picked", people.bob)

    assert await _seen_by(people.bob, job) == (1, 1, 0)
    async with thread_safe_user_session(people.alice) as session:
        await session.execute(update(Job).where(Job.id == job).values(is_public=True))
        await session.commit()


@pytest.mark.asyncio
async def test_a_picked_job_holding_a_dataset_never_goes_public(people: _People) -> None:
    await _atlas_held_by_alice(people)
    job = await _shared_job(people, "picked", people.bob)

    for session_of in (partial(thread_safe_user_session, people.alice), get_admin_session):
        with pytest.raises(DBAPIError, match="dataset"):
            async with session_of() as session:
                await session.execute(update(Job).where(Job.id == job).values(is_public=True))
                await session.commit()


@pytest.mark.asyncio
async def test_datasets_lacking_names_the_job_datasets_a_recipient_holds_no_grant_on(
    people: _People,
) -> None:
    atlas = await _atlas_held_by_alice(people)
    job = await _shared_job(people, "picked", people.bob)

    assert await datasets_lacking(people.alice, job, people.bob) == ["Mouse liver atlas"]
    assert await datasets_lacking(people.alice, job, people.admin) == []
    assert await datasets_lacking(people.bob, job, people.bob) == []
    async with get_admin_session() as session:
        await grant_dataset(session, atlas, people.bob, people.admin)
    assert await datasets_lacking(people.alice, job, people.bob) == []
    async with get_admin_session() as session:
        await revoke_dataset(session, atlas, people.bob)
        await delete_dataset(session, atlas, people.admin)
    assert await datasets_lacking(people.alice, job, people.bob) == ["Mouse liver atlas"]


@pytest.mark.asyncio
async def test_a_jobs_dataset_rule_never_changes(people: _People) -> None:
    job = await _shared_job(people, "picked", people.bob)

    with pytest.raises(DBAPIError, match="dataset_access"):
        async with get_admin_session() as session:
            await session.execute(
                update(Job).where(Job.id == job).values(dataset_access="all_granted")
            )
            await session.commit()
