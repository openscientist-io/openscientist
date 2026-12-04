"""The usage window reads the right rows and bins code runs and model calls."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.usage import slot_occupancy
from tests.admin.rows import api_key, at, code_run, job, model_call, spend, usage, user


async def test_the_window_holds_recent_and_unended_jobs_only(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    old = await job(db_session, owner, created=at(40), started=at(39), ended=at(30))
    recent = await job(db_session, owner, created=at(10), started=at(10), ended=at(9))
    queued = await job(db_session, owner, created=at(40), status="queued", iterations=0)

    ids = {loaded.id for loaded in (await usage(db_session)).jobs}

    assert ids == {recent.id, queued.id}
    assert old.id not in ids


async def test_a_regenerated_report_keeps_the_first_start(db_session: AsyncSession) -> None:
    """A report regeneration moves started_at to its own start, so the first
    model call dates the job's real start."""
    owner = await user(db_session, "ada")
    regenerated = await job(db_session, owner, created=at(10), started=at(1), ended=at(0.5))
    await spend(db_session, regenerated, when=at(9.5), usd=1.25)
    await spend(db_session, regenerated, when=at(0.9), usd=0.75)

    [loaded] = (await usage(db_session)).jobs

    assert loaded.first_start == at(9.5)
    assert loaded.cost_usd == 2.0


async def test_occupancy_splits_the_window_by_busy_slots(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    await job(db_session, owner, created=at(12), started=at(12), ended=at(6))
    await job(db_session, owner, created=at(12), started=at(12), ended=at(0))
    await job(db_session, owner, created=at(3), status="queued", iterations=0)

    assert slot_occupancy(await usage(db_session)) == {0: 0.5, 1: 0.25, 2: 0.25}


async def test_occupancy_clamps_runs_to_the_window(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    await job(db_session, owner, created=at(30), started=at(30), ended=at(18))
    await job(db_session, owner, created=at(6), started=at(6), status="running")

    assert slot_occupancy(await usage(db_session)) == {0: 0.5, 1: 0.5}


async def test_only_runs_stopped_at_the_executor_timeout_are_timeouts(
    db_session: AsyncSession,
) -> None:
    owner = await user(db_session, "ada")
    analysis = await job(db_session, owner, created=at(10), started=at(10), ended=at(1))
    for seconds, success in ((120, False), (200, False), (120, True)):
        await code_run(db_session, analysis, when=at(5), seconds=seconds, success=success)

    loaded = await usage(db_session)

    assert (loaded.code_runs, loaded.code_timeouts) == (3, 1)


async def test_code_runs_and_model_calls_are_binned_in_the_database(
    db_session: AsyncSession,
) -> None:
    owner = await user(db_session, "ada")
    analysis = await job(db_session, owner, created=at(10), started=at(10), ended=at(1))
    for seconds, success in ((0.5, True), (3, True), (700, False)):
        await code_run(db_session, analysis, when=at(5), seconds=seconds, success=success)
    await code_run(db_session, analysis, when=at(30), seconds=3, success=True)
    await model_call(db_session, analysis, when=at(5), first_event=1.5, duration=400)

    loaded = await usage(db_session)

    assert loaded.code_buckets == {
        True: [1, 1, 0, 0, 0, 0, 0, 0, 0],
        False: [0, 0, 0, 0, 0, 0, 0, 0, 1],
    }
    assert loaded.code_runs == 3
    assert loaded.llm_buckets["first_event"] == [0, 1, 0, 0, 0, 0, 0, 0, 0]
    assert loaded.llm_buckets["duration"] == [0, 0, 0, 0, 0, 0, 0, 0, 1]


async def test_api_keys_are_read_for_users_who_cancelled_before_a_start(
    db_session: AsyncSession,
) -> None:
    script = await user(db_session, "script")
    await job(db_session, script, created=at(5), ended=at(4), status="cancelled", iterations=0)
    await api_key(db_session, script.id, last_used=at(4))
    other = await user(db_session, "other")
    await job(db_session, other, created=at(5), started=at(5), ended=at(4))
    await api_key(db_session, other.id, last_used=at(4))

    assert (await usage(db_session)).api_key_last_used == {script.id: at(4)}
