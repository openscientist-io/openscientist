"""Each model profile's limits against its own ledger rows and calls in flight."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openscientist import budget
from openscientist.agent.base import TokenUsage
from openscientist.billed_spend import Billing
from openscientist.database.models import CostRecord, Job
from openscientist.llm_reservations import ModelCallReservation, reserve_model_call
from tests.admin_row import (
    reset_admin_settings_row,
    set_admin_settings_row,
    set_model_profile_choice,
)

MODEL = "profile-budget-model"
UNPRICED_MODEL = "no-such-model-12345"
#: Costs $0.30 at the patched price.
ESTIMATE = TokenUsage(input_tokens=100, output_tokens=100)


@pytest_asyncio.fixture(autouse=True)
async def settings(test_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    await set_admin_settings_row(test_engine)
    monkeypatch.setattr(
        "openscientist.providers.pricing._get_litellm_pricing",
        lambda: {MODEL: {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002}},
    )
    monkeypatch.setattr(budget, "read_billing", AsyncMock(return_value=Billing()))
    yield
    await reset_admin_settings_row(test_engine)


def _profile() -> str:
    """A profile id no other test's ledger rows carry."""
    return f"profile-{uuid4().hex[:8]}"


@asynccontextmanager
async def job_on(
    engine: AsyncEngine, profile_id: str, costs: tuple[tuple[float, datetime | None], ...] = ()
) -> AsyncIterator[UUID]:
    """A job on ``profile_id`` and its ledger rows, deleted again afterwards."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        job = Job(research_question="Profile budget?", model_profile_id=profile_id)
        session.add(job)
        await session.commit()
        for cost, when in costs:
            record = CostRecord(
                job_id=job.id,
                model_profile_id=profile_id,
                operation_type="discovery",
                provider="anthropic",
                model=MODEL,
                input_tokens=1,
                output_tokens=1,
                cost_usd=cost,
            )
            if when is not None:
                record.created_at = when
            session.add(record)
        await session.commit()
    try:
        yield job.id
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(CostRecord).where(CostRecord.model_profile_id == profile_id))
            await conn.execute(delete(Job).where(Job.id == job.id))


async def test_a_profile_month_limit_refuses_only_that_profiles_jobs(
    test_engine: AsyncEngine,
) -> None:
    capped, other = _profile(), _profile()
    await set_model_profile_choice(test_engine, capped, max_spend_month_usd=5.0)
    await set_model_profile_choice(test_engine, other, max_spend_month_usd=5.0)
    async with (
        job_on(test_engine, capped, ((5.0, None),)) as capped_job,
        job_on(test_engine, other, ((4.0, None),)) as other_job,
    ):
        refused = await budget.check_budget(
            job_id=capped_job, profile_id=capped, provider_id="anthropic"
        )
        allowed = await budget.check_budget(
            job_id=other_job, profile_id=other, provider_id="anthropic"
        )

    assert (refused.ok, refused.limit) == (False, "profile_month")
    assert refused.message is not None
    assert refused.message.startswith(f"Model profile {capped} monthly spend limit of $5.00")
    assert allowed.ok is True


async def test_the_profile_24h_limit_counts_only_the_last_24_hours(
    test_engine: AsyncEngine,
) -> None:
    profile = _profile()
    await set_model_profile_choice(test_engine, profile, max_spend_24h_usd=5.0)
    older = datetime.now(UTC) - timedelta(hours=30)
    async with job_on(test_engine, profile, ((5.0, older), (4.0, None))) as job_id:
        allowed = await budget.check_budget(
            job_id=job_id, profile_id=profile, provider_id="anthropic"
        )
        async with AsyncSession(test_engine) as session:
            session.add(
                CostRecord(
                    job_id=job_id,
                    model_profile_id=profile,
                    operation_type="discovery",
                    provider="anthropic",
                    model=MODEL,
                    input_tokens=1,
                    output_tokens=1,
                    cost_usd=1.0,
                )
            )
            await session.commit()
        refused = await budget.check_budget(
            job_id=job_id, profile_id=profile, provider_id="anthropic"
        )

    assert allowed.ok is True
    assert (refused.ok, refused.limit) == (False, "profile_24h")


@pytest.mark.parametrize(
    ("deployment_cap", "profile_cap", "limit", "opening"),
    [
        (10.0, 3.0, "profile_job_cap", "Model profile {profile} job cost limit of $3.00 reached"),
        (2.0, 3.0, "job_cap", "Job cost limit of $2.00 reached"),
        (None, 3.0, "profile_job_cap", "Model profile {profile} job cost limit of $3.00 reached"),
    ],
)
async def test_a_job_stops_at_the_lower_cap_and_the_refusal_names_it(
    test_engine: AsyncEngine,
    deployment_cap: float | None,
    profile_cap: float,
    limit: str,
    opening: str,
) -> None:
    profile = _profile()
    await set_admin_settings_row(test_engine, max_job_cost_usd=deployment_cap)
    await set_model_profile_choice(test_engine, profile, max_job_cost_usd=profile_cap)
    async with job_on(test_engine, profile, ((4.0, None),)) as job_id:
        verdict = await budget.check_budget(
            job_id=job_id, profile_id=profile, provider_id="anthropic"
        )

    assert (verdict.ok, verdict.limit) == (False, limit)
    assert verdict.message is not None
    assert verdict.message.startswith(opening.format(profile=profile))
    # The usage hint on the deployment cap counts only stops at that cap.
    assert (budget.JOB_COST_LIMIT_REACHED in verdict.message) is (limit == "job_cap")


async def test_a_deleted_jobs_spend_keeps_counting_toward_its_profile(
    test_engine: AsyncEngine,
) -> None:
    profile = _profile()
    await set_model_profile_choice(test_engine, profile, max_spend_month_usd=5.0)
    async with job_on(test_engine, profile) as job_id:
        async with AsyncSession(test_engine) as session:
            session.add(
                CostRecord(
                    job_id=None,
                    model_profile_id=profile,
                    operation_type="discovery",
                    provider="anthropic",
                    model=MODEL,
                    input_tokens=1,
                    output_tokens=1,
                    cost_usd=5.0,
                )
            )
            await session.commit()
        verdict = await budget.check_budget(
            job_id=job_id, profile_id=profile, provider_id="anthropic"
        )

    assert (verdict.ok, verdict.limit) == (False, "profile_month")


async def test_calls_in_flight_count_toward_their_profile_and_settle_onto_it(
    test_engine: AsyncEngine,
) -> None:
    profile, other = _profile(), _profile()
    await set_model_profile_choice(test_engine, profile, max_spend_month_usd=0.3)
    await set_model_profile_choice(test_engine, other, max_spend_month_usd=0.3)
    async with job_on(test_engine, profile) as job_id, job_on(test_engine, other) as other_job:
        reservation = await reserve_model_call(
            job_id=str(job_id),
            kind="discovery",
            model=MODEL,
            provider_id="anthropic",
            profile_id=profile,
            buckets=ESTIMATE,
        )
        assert isinstance(reservation, ModelCallReservation)
        in_flight = await budget.check_budget(
            job_id=job_id, profile_id=profile, provider_id="anthropic"
        )
        elsewhere = await budget.check_budget(
            job_id=other_job, profile_id=other, provider_id="anthropic"
        )
        spends = await budget.profile_spends()
        # The job is deleted while its call runs, and the row still lands on its profile.
        async with test_engine.begin() as conn:
            await conn.execute(delete(Job).where(Job.id == job_id))
        await reservation.settle([], complete=False)
        async with AsyncSession(test_engine) as session:
            settled = (
                await session.scalars(
                    select(CostRecord.model_profile_id).where(
                        CostRecord.model_profile_id == profile
                    )
                )
            ).all()

    assert (in_flight.ok, in_flight.limit) == (False, "profile_month")
    assert elsewhere.ok is True
    assert spends[profile].reserved == pytest.approx(0.3)
    assert spends[profile].month == pytest.approx(0.3)
    assert other not in spends
    assert settled == [profile]


async def test_an_unpriced_model_is_refused_while_its_profile_has_a_limit(
    test_engine: AsyncEngine,
) -> None:
    limited, free = _profile(), _profile()
    await set_model_profile_choice(test_engine, limited, warn_spend_24h_usd=1.0)
    await set_model_profile_choice(test_engine, free)

    refused = await budget.check_budget(
        profile_id=limited, provider_id="anthropic", model=UNPRICED_MODEL, include_unpriced=True
    )
    allowed = await budget.check_budget(
        profile_id=free, provider_id="anthropic", model=UNPRICED_MODEL, include_unpriced=True
    )
    self_hosted = await budget.check_budget(
        profile_id=limited, provider_id="ollama", model=UNPRICED_MODEL, include_unpriced=True
    )

    assert (refused.ok, refused.limit) == (False, "unpriced_model")
    assert allowed.ok is True
    assert self_hosted.ok is True


def test_the_profile_verdict_names_the_reached_limit_and_ignores_unset_ones() -> None:
    spend = budget.ProfileSpend(profile_id="p", ledger_month=8.0, ledger_24h=2.0, reserved=1.0)

    assert budget.profile_limit_verdict(spend, budget.ProfileLimits()) is None
    month = budget.profile_limit_verdict(spend, budget.ProfileLimits(month=9.0))
    day = budget.profile_limit_verdict(spend, budget.ProfileLimits(month=10.0, last_24h=3.0))

    assert month is not None and month.limit == "profile_month"
    assert month.message == (
        "Model profile p monthly spend limit of $9.00 reached: the profile has spent $8.00, "
        "with $1.00 more in model calls still running this calendar month (UTC)."
    )
    assert day is not None and day.limit == "profile_24h"
