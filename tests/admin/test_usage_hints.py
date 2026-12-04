"""Each settings hint fires on the usage that calls for it, and stays quiet otherwise."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin.usage import format_span
from openscientist.admin.usage_hints import Hint, available_memory_mib, usage_hints
from openscientist.admin_settings import AdminSettingsValues
from tests.admin.rows import ADMIN, api_key, at, code_run, job, usage, user

_GIB = 1024
_MINUTES = timedelta(minutes=1)


async def _hints(
    session: AsyncSession,
    settings: AdminSettingsValues = ADMIN,
    memory_mib: int | None = 64 * _GIB,
) -> list[Hint]:
    return usage_hints(
        await usage(session, settings), settings, memory_mib=memory_mib, executors_per_job=2
    )


def _for(hints: list[Hint], setting: str) -> list[Hint]:
    return [hint for hint in hints if hint.setting == setting]


async def _three_users_wait(session: AsyncSession) -> None:
    """Three users, each with two jobs that waited 2h40m behind both slots.
    Each slot runs a chain of 2h40m jobs from 20 h ago, and each job is
    submitted as the one before it starts."""
    ops = await user(session, "ops")
    owners = [await user(session, name) for name in ("ada", "bea", "cal")]
    for _ in range(2):
        await job(session, ops, created=at(20), started=at(20), ended=at(20) + 160 * _MINUTES)
        for index, owner in enumerate(owners):
            created = at(20) + index * 160 * _MINUTES
            started = created + 160 * _MINUTES
            await job(
                session, owner, created=created, started=started, ended=started + 160 * _MINUTES
            )


async def test_several_waiting_users_suggest_raising_concurrency(
    db_session: AsyncSession,
) -> None:
    await _three_users_wait(db_session)

    [hint] = _for(await _hints(db_session), "max_concurrent_jobs")

    assert hint.evidence == (
        "3 users waited a median of 2h40m (p90 2h40m) with every slot busy before 6 jobs "
        "started over the last 24 h, and slots were full 44% of the time."
    )
    assert hint.advice == (
        "Raise it to 3. The 64.0 GiB available fits up to 6 jobs at 10.0 GiB "
        "(8192 MiB agent plus 2 executors at 1024 MiB) each."
    )


async def test_waits_with_a_free_slot_do_not_ask_for_capacity(db_session: AsyncSession) -> None:
    """Jobs held by a budget limit or a paused scheduler wait while a slot is
    free, and more slots would start none of them sooner."""
    for index, name in enumerate(("ada", "bea", "cal")):
        owner = await user(db_session, name)
        for offset in (0, 1):
            created = at(20 - 6 * index - 3 * offset)
            started = created + 160 * _MINUTES
            await job(
                db_session, owner, created=created, started=started, ended=started + 60 * _MINUTES
            )

    assert [hint.advice for hint in _for(await _hints(db_session), "max_concurrent_jobs")] == [
        "Lower it to 1 to cap the memory jobs may take at once."
    ]


async def test_memory_that_cannot_hold_another_job_is_named_as_the_limit(
    db_session: AsyncSession,
) -> None:
    await _three_users_wait(db_session)

    [hint] = _for(await _hints(db_session, memory_mib=12 * _GIB), "max_concurrent_jobs")

    assert hint.advice.startswith("Memory is the limit. 12.0 GiB is available with 0 jobs running")
    assert "so 3 slots would not fit" in hint.advice


async def test_unreadable_memory_leaves_the_fit_to_the_admin(db_session: AsyncSession) -> None:
    await _three_users_wait(db_session)

    [hint] = _for(await _hints(db_session, memory_mib=None), "max_concurrent_jobs")

    assert hint.advice.startswith("Raise it to 3 if 3 jobs at 10.0 GiB")
    assert hint.advice.endswith("which could not be read here.")


async def test_one_users_batch_cancelled_before_starting_does_not_ask_for_capacity(
    db_session: AsyncSession,
) -> None:
    """The night of 3 to 4 Dec, where a script's 37 jobs were each cancelled
    61 minutes after submission and never held a slot."""
    script = await user(db_session, "script")
    for index in range(37):
        created = at(20) + index * 17 * _MINUTES
        await job(
            db_session,
            script,
            created=created,
            ended=created + 61 * _MINUTES,
            status="cancelled",
            iterations=0,
        )
    await api_key(db_session, script.id, last_used=at(9))
    for name in ("bea", "cal"):
        owner = await user(db_session, name)
        for hours in (18, 12):
            started = at(hours) + 1 * _MINUTES
            await job(
                db_session,
                owner,
                created=at(hours),
                started=started,
                ended=started + 60 * _MINUTES,
            )

    hints = _for(await _hints(db_session), "max_concurrent_jobs")

    assert [hint.advice for hint in hints] == [
        "An API client is probably timing out on queue time. "
        "Contact the user rather than raising capacity."
    ]
    assert hints[0].evidence == (
        f"{script.email} cancelled 37 queued jobs before they started over the last 24 h, "
        "each about 61 min after submitting it. "
        "Their API key was last used at 03 Dec 23:00 UTC."
    )


async def test_cancels_at_scattered_delays_get_no_timeout_diagnosis(
    db_session: AsyncSession,
) -> None:
    owner = await user(db_session, "dan")
    for index, delay in enumerate((5, 30, 70, 120, 300)):
        created = at(20 - index)
        await job(
            db_session,
            owner,
            created=created,
            ended=created + delay * _MINUTES,
            status="cancelled",
            iterations=0,
        )

    [hint] = _for(await _hints(db_session), "max_concurrent_jobs")

    assert "a median of 70 min after submitting it" in hint.evidence
    assert hint.advice.startswith("These jobs never held a slot")


async def test_four_cancels_are_too_few_for_a_hint(db_session: AsyncSession) -> None:
    owner = await user(db_session, "eve")
    for index in range(4):
        created = at(20 - index)
        await job(
            db_session,
            owner,
            created=created,
            ended=created + 61 * _MINUTES,
            status="cancelled",
            iterations=0,
        )

    assert await _hints(db_session) == []


async def _a_waits_behind_full_slots(session: AsyncSession, *, b_shares: bool) -> None:
    """Both slots busy from 23 h to 2 h ago, 87.5% of the window. Four of
    ada's jobs wait 30 minutes and 7.5 hours, 0 and 7 hours of it behind both
    slots, and the last pair is bea's when ``b_shares`` and ada's otherwise."""
    ada = await user(session, "ada")
    for started in (at(23), at(23), at(16), at(16)):
        await job(
            session, ada, created=at(23.5), started=started, ended=started + timedelta(hours=7)
        )
    owner = await user(session, "bea") if b_shares else ada
    created = at(9) if b_shares else at(23.5)
    for _ in range(2):
        await job(session, owner, created=created, started=at(9), ended=at(2))


async def test_full_slots_shared_with_a_waiting_user_suggest_raising(
    db_session: AsyncSession,
) -> None:
    await _a_waits_behind_full_slots(db_session, b_shares=True)

    [hint] = _for(await _hints(db_session), "max_concurrent_jobs")

    assert hint.evidence == (
        "1 user waited a median of 3h30m (p90 7h00m) with every slot busy before 4 jobs "
        "started over the last 24 h, and slots were full 88% of the time."
    )
    assert hint.advice.startswith("Raise it to 3.")


async def test_one_user_filling_every_slot_does_not_ask_for_capacity(
    db_session: AsyncSession,
) -> None:
    await _a_waits_behind_full_slots(db_session, b_shares=False)

    assert _for(await _hints(db_session), "max_concurrent_jobs") == []


async def test_idle_slots_suggest_lowering(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ada")
    for hours in (20, 12, 4):
        await job(db_session, owner, created=at(hours), started=at(hours), ended=at(hours - 1))

    [hint] = _for(
        await _hints(db_session, replace(ADMIN, max_concurrent_jobs=4)), "max_concurrent_jobs"
    )

    assert hint.evidence == (
        "At most 1 of 4 slots were busy at once over the last 24 h, "
        "and slots were busy 3% of the time."
    )
    assert hint.advice == "Lower it to 1 to cap the memory jobs may take at once."


async def test_a_quiet_window_gives_no_hint(db_session: AsyncSession) -> None:
    assert await _hints(db_session, replace(ADMIN, max_concurrent_jobs=4)) == []


async def _ended_jobs(session: AsyncSession, count: int) -> None:
    owner = await user(session, "fay")
    for index in range(count):
        await job(
            session, owner, created=at(23 - index), started=at(23 - index), ended=at(22.5 - index)
        )


async def test_jobs_stopped_by_the_cost_limit_are_counted_with_their_times(
    db_session: AsyncSession,
) -> None:
    await _ended_jobs(db_session, 7)
    owner = await user(db_session, "gus")
    note = "Job cost limit of $5.00 reached: the job has spent $5.10."
    await job(db_session, owner, created=at(8), started=at(8), ended=at(7), stop_note=note)
    await job(db_session, owner, created=at(6), started=at(6), ended=at(5), stop_note=note)
    await job(
        db_session,
        owner,
        created=at(4),
        started=at(4),
        ended=at(3),
        status="failed",
        error=f"Report generation failed: {note}",
    )

    [hint] = _for(await _hints(db_session), "max_job_cost_usd")

    assert hint.evidence == (
        "3 of 10 jobs that ended over the last 24 h stopped at the $5.00 job cost limit, "
        "between 04 Dec 01:00 UTC and 04 Dec 05:00 UTC."
    )


async def test_cost_limit_stops_at_one_moment_name_that_moment(db_session: AsyncSession) -> None:
    await _ended_jobs(db_session, 8)
    owner = await user(db_session, "gus")
    note = "Job cost limit of $5.00 reached: the job has spent $5.10."
    for _ in range(2):
        await job(db_session, owner, created=at(8), started=at(8), ended=at(5), stop_note=note)

    [hint] = _for(await _hints(db_session), "max_job_cost_usd")

    assert hint.evidence == (
        "2 of 10 jobs that ended over the last 24 h stopped at the $5.00 job cost limit, "
        "at 04 Dec 03:00 UTC."
    )


async def test_one_job_at_the_cost_limit_gives_no_hint(db_session: AsyncSession) -> None:
    await _ended_jobs(db_session, 9)
    owner = await user(db_session, "gus")
    note = "Job cost limit of $5.00 reached: the job has spent $5.10."
    await job(db_session, owner, created=at(8), started=at(8), ended=at(7), stop_note=note)

    assert _for(await _hints(db_session), "max_job_cost_usd") == []


async def test_runs_ended_by_the_agent_timeout_are_counted(db_session: AsyncSession) -> None:
    await _ended_jobs(db_session, 6)
    owner = await user(db_session, "hal")
    for hours in (6, 2):
        await job(
            db_session,
            owner,
            created=at(hours + 4),
            started=at(hours + 4),
            ended=at(hours),
            status="failed",
            error="Job timed out after 4.0 hours",
        )

    [hint] = _for(await _hints(db_session), "agent_timeout_seconds")

    assert hint.evidence == (
        "2 of 8 runs that ended over the last 24 h hit the 4h00m agent timeout, "
        "between 04 Dec 02:00 UTC and 04 Dec 06:00 UTC."
    )


async def test_one_agent_timeout_gives_no_hint(db_session: AsyncSession) -> None:
    await _ended_jobs(db_session, 7)
    owner = await user(db_session, "hal")
    await job(
        db_session,
        owner,
        created=at(6),
        started=at(6),
        ended=at(2),
        status="failed",
        error="Job timed out after 4.0 hours",
    )

    assert _for(await _hints(db_session), "agent_timeout_seconds") == []


async def test_code_runs_cut_at_the_executor_timeout_are_counted(
    db_session: AsyncSession,
) -> None:
    owner = await user(db_session, "ivy")
    analysis = await job(db_session, owner, created=at(10), started=at(10), ended=at(1))
    for index in range(15):
        await code_run(db_session, analysis, when=at(9) + index * _MINUTES, seconds=4, success=True)
    for index in range(5):
        await code_run(
            db_session, analysis, when=at(5) + index * _MINUTES, seconds=120, success=False
        )

    [hint] = _for(await _hints(db_session), "executor_timeout_seconds")

    assert hint.evidence == ("5 of 20 code runs over the last 24 h hit the 120 s executor timeout.")


async def test_code_runs_failing_fast_are_no_timeouts(db_session: AsyncSession) -> None:
    owner = await user(db_session, "ivy")
    analysis = await job(db_session, owner, created=at(10), started=at(10), ended=at(1))
    for index in range(15):
        await code_run(db_session, analysis, when=at(9) + index * _MINUTES, seconds=4, success=True)
    for index in range(5):
        await code_run(
            db_session, analysis, when=at(5) + index * _MINUTES, seconds=30, success=False
        )

    assert _for(await _hints(db_session), "executor_timeout_seconds") == []


def test_available_memory_is_read_from_meminfo(tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       65536000 kB\nMemAvailable:   26214400 kB\n")

    assert available_memory_mib(meminfo) == 25600
    assert available_memory_mib(tmp_path / "absent") is None
    meminfo.write_text("MemTotal:       65536000 kB\nMemFree:        26214400 kB\n")
    assert available_memory_mib(meminfo) is None


def test_spans_read_in_the_largest_fitting_unit() -> None:
    assert [format_span(seconds) for seconds in (45, 3660, 9600, 273_600)] == [
        "45 s",
        "61 min",
        "2h40m",
        "3d4h",
    ]
