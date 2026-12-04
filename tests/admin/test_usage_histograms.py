"""The Usage tab bins the usage window into its histograms."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.usage_histograms import Histogram, usage_histograms
from tests.admin.rows import ADMIN, at, code_run, job, model_call, spend, usage, user

_MINUTES = timedelta(minutes=1)


def _chart(histograms: list[Histogram], key: str) -> Histogram:
    return next(histogram for histogram in histograms if histogram.key == key)


async def test_queue_waits_are_binned_per_user(db_session: AsyncSession) -> None:
    ada = await user(db_session, "ada")
    bea = await user(db_session, "bea")
    for owner, wait_minutes in ((ada, 0.5), (ada, 90), (bea, 600)):
        created = at(20)
        started = created + wait_minutes * _MINUTES
        await job(db_session, owner, created=created, started=started, ended=started + _MINUTES)

    wait = _chart(usage_histograms(await usage(db_session), ADMIN), "queue_wait")

    assert wait.categories == [
        "0-1 min",
        "1-5 min",
        "5-15 min",
        "15-30 min",
        "30-60 min",
        "1-2 h",
        "2-4 h",
        "4-8 h",
        "8 h+",
    ]
    assert wait.series == {
        ada.email: [1, 0, 0, 0, 0, 1, 0, 0, 0],
        bea.email: [0, 0, 0, 0, 0, 0, 0, 0, 1],
    }


async def test_occupancy_splits_the_window_by_busy_slots(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    await job(db_session, owner, created=at(12), started=at(12), ended=at(6))
    await job(db_session, owner, created=at(12), started=at(12), ended=at(0))

    occupancy = _chart(usage_histograms(await usage(db_session), ADMIN), "occupancy")

    assert occupancy.categories == ["0", "1", "2"]
    assert occupancy.series == {"Time": [50.0, 25.0, 25.0]}
    assert occupancy.note == "Max concurrent jobs 2, all slots busy 25% of the time"


async def test_code_runs_and_model_calls_chart_their_buckets(
    db_session: AsyncSession,
) -> None:
    owner = await user(db_session, "ada")
    analysis = await job(db_session, owner, created=at(10), started=at(10), ended=at(1))
    for seconds, success in ((0.5, True), (3, True), (700, False)):
        await code_run(db_session, analysis, when=at(5), seconds=seconds, success=success)
    await code_run(db_session, analysis, when=at(30), seconds=3, success=True)
    await model_call(db_session, analysis, when=at(5), first_event=1.5, duration=400)

    histograms = usage_histograms(await usage(db_session), ADMIN)

    code = _chart(histograms, "code_runs")
    assert code.categories[0] == "0-1 s"
    assert code.categories[-1] == "600+ s"
    assert code.series == {
        "Succeeded": [1, 1, 0, 0, 0, 0, 0, 0, 0],
        "Failed": [0, 0, 0, 0, 0, 0, 0, 0, 1],
    }
    llm = _chart(histograms, "llm_latency")
    assert llm.series["First event"] == [0, 1, 0, 0, 0, 0, 0, 0, 0]
    assert llm.series["Whole call"] == [0, 0, 0, 0, 0, 0, 0, 0, 1]


async def test_cost_bins_end_at_the_job_cost_limit(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    for usd in (0.2, 4.9, 6.0):
        spent = await job(db_session, owner, created=at(10), started=at(10), ended=at(9))
        await spend(db_session, spent, when=at(9.5), usd=usd)

    cost = _chart(usage_histograms(await usage(db_session), ADMIN), "cost")

    assert cost.categories[0] == "$0.00-0.50"
    assert cost.categories[-1] == "$5.00+"
    assert cost.series == {"Jobs": [1, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1]}


async def test_cancel_delays_are_binned_per_user(db_session: AsyncSession) -> None:
    ada = await user(db_session, "ada")
    bea = await user(db_session, "bea")
    for owner, minutes in ((ada, 3), (ada, 20), (bea, 45)):
        await job(
            db_session, owner, created=at(5), ended=at(5) + minutes * _MINUTES, status="cancelled"
        )
    await job(db_session, bea, created=at(5), started=at(4), ended=at(3), status="cancelled")

    cancel = _chart(usage_histograms(await usage(db_session), ADMIN), "cancel_delay")

    assert cancel.note == "3 queued jobs cancelled by 2 users"
    assert cancel.series == {
        ada.email: [0, 1, 0, 1, 0, 0, 0, 0, 0],
        bea.email: [0, 0, 0, 0, 1, 0, 0, 0, 0],
    }


async def test_a_window_without_cancels_says_so(db_session: AsyncSession) -> None:
    cancel = _chart(usage_histograms(await usage(db_session), ADMIN), "cancel_delay")

    assert cancel.note == "No queued job was cancelled"
    assert cancel.series == {}


async def test_run_durations_are_binned_per_outcome(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    for status, start, minutes in (
        ("completed", 10, 5),
        ("failed", 10, 120),
        ("cancelled", 20, 540),
    ):
        begun = at(start)
        await job(
            db_session,
            owner,
            created=begun,
            started=begun,
            ended=begun + minutes * _MINUTES,
            status=status,
        )

    duration = _chart(usage_histograms(await usage(db_session), ADMIN), "run_duration")

    assert duration.categories == [
        "0-5 min",
        "5-15 min",
        "15-30 min",
        "30-60 min",
        "1-2 h",
        "2-4 h",
        "4-8 h",
        "8 h+",
    ]
    assert duration.series == {
        "Completed": [0, 1, 0, 0, 0, 0, 0, 0],
        "Failed": [0, 0, 0, 0, 0, 1, 0, 0],
        "Cancelled": [0, 0, 0, 0, 0, 0, 0, 1],
    }


async def test_iterations_reach_past_the_limit(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    for iterations in (0, 3, 7):
        await job(
            db_session, owner, created=at(10), started=at(10), ended=at(9), iterations=iterations
        )

    reached = _chart(usage_histograms(await usage(db_session), ADMIN), "iterations")

    assert reached.categories == ["0", "1", "2", "3", "4", "5", "6", "7"]
    assert reached.series["Completed"] == [1, 0, 0, 1, 0, 0, 0, 1]


async def test_cost_bins_without_a_limit_are_fixed(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    for usd in (0.05, 0.1, 60.0):
        spent = await job(db_session, owner, created=at(10), started=at(10), ended=at(9))
        await spend(db_session, spent, when=at(9.5), usd=usd)
    uncapped = replace(ADMIN, max_job_cost_usd=None)

    cost = _chart(usage_histograms(await usage(db_session, uncapped), uncapped), "cost")

    assert cost.categories[0] == "$0.00-0.10"
    assert cost.categories[-1] == "$50.00+"
    assert cost.series == {"Jobs": [1, 1, 0, 0, 0, 0, 0, 0, 0, 1]}
    assert cost.note == "No job cost limit, median $0.10"
