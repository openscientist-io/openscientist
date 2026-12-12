"""Behaviour tests for the web's budget enforcement against the ledger and billing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openscientist import budget
from openscientist.billed_spend import AccountBill, Billing, UnbilledProfile
from openscientist.database.models import CostRecord, Job
from openscientist.providers.base import CostInfo
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row

UNPRICED_MODEL = "no-such-model-12345"
PRICED_MODEL = "claude-sonnet-4-6"


@pytest_asyncio.fixture(autouse=True)
async def admin_settings_row(test_engine: AsyncEngine):
    """The limits the check reads, reset to the defaults between tests."""
    await set_admin_settings_row(test_engine)
    try:
        yield
    finally:
        await reset_admin_settings_row(test_engine)


@asynccontextmanager
async def committed(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session that really commits, so the app's own sessions see the rows."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session


async def _job(session: AsyncSession, **overrides) -> Job:
    job = Job(research_question="Test?", **overrides)
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


def _message(verdict: budget.BudgetVerdict, *needles: str) -> None:
    """A refused verdict names each needle in its message."""
    assert verdict.message is not None
    for needle in needles:
        assert needle in verdict.message


async def _cost(
    session: AsyncSession, job_id: UUID, cost: float, when: datetime | None = None
) -> None:
    record = CostRecord(
        job_id=job_id,
        model_profile_id="default",
        operation_type="discovery",
        provider="anthropic",
        model=PRICED_MODEL,
        input_tokens=100,
        output_tokens=100,
        cost_usd=cost,
    )
    if when is not None:
        record.created_at = when
    session.add(record)
    await session.commit()


@asynccontextmanager
async def job_with_costs(
    engine: AsyncEngine, costs: list[tuple[float, datetime | None]]
) -> AsyncIterator[Job]:
    """A job and its ledger rows, deleted again so the deployment-wide sums
    of the next test start clean."""
    async with committed(engine) as session:
        job = await _job(session)
        for cost, when in costs:
            await _cost(session, job.id, cost, when=when)
        try:
            yield job
        finally:
            await session.execute(delete(CostRecord).where(CostRecord.job_id == job.id))
            await session.execute(delete(Job).where(Job.id == job.id))
            await session.commit()


def _bill(month: float | None, recent: float | None) -> CostInfo:
    return CostInfo(
        provider_name="stub",
        month_spend_usd=month,
        recent_spend_usd=recent,
        recent_period_hours=24,
    )


def billing_patch(total: float | None, recent: float | None):
    """The default profile alone on an account billed ``total`` this month and
    ``recent`` over the last 24 hours, or unreadable for None."""
    billed = None if total is None and recent is None else _bill(total, recent)
    billing = Billing((AccountBill(("stub", "1"), "stub", ("default",), billed),))
    return patch.object(budget, "read_billing", AsyncMock(return_value=billing))


async def default_month() -> float:
    return (await budget._profile_ledger("default")).get("default", (0.0, 0.0))[0]


class TestUnpricedModel:
    async def test_a_limit_set_refuses_an_unpriced_cloud_model(
        self, test_engine: AsyncEngine
    ) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 1000.0)
        verdict = await budget.check_budget(
            profile_id=None, provider_id="anthropic", model=UNPRICED_MODEL, include_unpriced=True
        )
        assert verdict.ok is False
        assert verdict.limit == "unpriced_model"
        _message(verdict, UNPRICED_MODEL)

    async def test_no_limit_set_allows_an_unpriced_cloud_model(
        self, test_engine: AsyncEngine
    ) -> None:
        verdict = await budget.check_budget(
            profile_id=None, provider_id="anthropic", model=UNPRICED_MODEL, include_unpriced=True
        )
        assert verdict.ok is True
        assert verdict.limit is None

    @pytest.mark.parametrize("provider_id", ["ollama", "vllm", "llamacpp"])
    async def test_self_hosted_providers_are_exempt(
        self, test_engine: AsyncEngine, provider_id: str
    ) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 1000.0)
        verdict = await budget.check_budget(
            profile_id=None, provider_id=provider_id, model=UNPRICED_MODEL, include_unpriced=True
        )
        assert verdict.ok is True

    async def test_the_warning_threshold_counts_as_a_limit_set(
        self, test_engine: AsyncEngine
    ) -> None:
        _, _, baseline = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, warn_project_spend_24h_usd=baseline + 50.0)
        verdict = await budget.check_budget(
            profile_id=None, provider_id="bedrock", model=UNPRICED_MODEL, include_unpriced=True
        )
        assert verdict.ok is False
        assert verdict.limit == "unpriced_model"

    async def test_a_priced_model_is_allowed(self, test_engine: AsyncEngine) -> None:
        await set_admin_settings_row(test_engine, max_job_cost_usd=10.0)
        verdict = await budget.check_budget(
            profile_id=None, provider_id="bedrock", model=PRICED_MODEL, include_unpriced=True
        )
        assert verdict.ok is True

    async def test_the_unpriced_check_is_skipped_when_asked_for(
        self, test_engine: AsyncEngine
    ) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 1000.0)
        verdict = await budget.check_budget(
            profile_id=None, provider_id="anthropic", model=UNPRICED_MODEL, include_unpriced=False
        )
        assert verdict.ok is True


class TestJobCap:
    async def test_a_job_exactly_at_its_cap_is_refused(self, test_engine: AsyncEngine) -> None:
        await set_admin_settings_row(test_engine, max_job_cost_usd=10.0)
        async with job_with_costs(test_engine, [(4.0, None), (6.0, None)]) as job:
            verdict = await budget.check_budget(
                profile_id=None,
                job_id=job.id,
                provider_id="bedrock",
                model=PRICED_MODEL,
                include_unpriced=True,
            )
        assert verdict.ok is False
        assert verdict.limit == "job_cap"
        _message(verdict, "Job cost limit", "$10.00")

    async def test_a_job_below_its_cap_is_allowed(self, test_engine: AsyncEngine) -> None:
        await set_admin_settings_row(test_engine, max_job_cost_usd=10.0)
        async with job_with_costs(test_engine, [(9.99, None)]) as job:
            verdict = await budget.check_budget(
                profile_id=None, job_id=job.id, provider_id="bedrock", model=PRICED_MODEL
            )
        assert verdict.ok is True

    async def test_a_null_job_cap_is_no_limit(self, test_engine: AsyncEngine) -> None:
        async with job_with_costs(test_engine, [(1000.0, None)]) as job:
            verdict = await budget.check_budget(
                profile_id=None, job_id=job.id, provider_id="bedrock"
            )
        assert verdict.ok is True

    async def test_the_job_cap_counts_only_the_job_own_rows(self, test_engine: AsyncEngine) -> None:
        await set_admin_settings_row(test_engine, max_job_cost_usd=10.0)
        async with (
            job_with_costs(test_engine, [(100.0, None)]),
            job_with_costs(test_engine, [(2.0, None)]) as job,
        ):
            verdict = await budget.check_budget(
                profile_id=None, job_id=job.id, provider_id="bedrock"
            )
        assert verdict.ok is True


class TestProjectSpend:
    async def test_project_month_uses_the_higher_of_ledger_and_billed(
        self, test_engine: AsyncEngine
    ) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 100.0)
        with billing_patch(total=await default_month() + 500.0, recent=50.0):
            async with job_with_costs(test_engine, [(10.0, None)]):
                verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
        assert verdict.ok is False
        assert verdict.limit == "project_month"
        _message(verdict, f"${baseline + 500.0:.2f}")

    async def test_the_ledger_wins_when_it_is_higher_than_the_billing(
        self, test_engine: AsyncEngine
    ) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 100.0)
        with billing_patch(total=await default_month() + 10.0, recent=1.0):
            async with job_with_costs(test_engine, [(500.0, None)]):
                verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
        assert verdict.ok is False
        assert verdict.limit == "project_month"
        _message(verdict, f"${baseline + 500.0:.2f}")

    async def test_no_billed_total_counts_the_ledger_only(self, test_engine: AsyncEngine) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 100.0)
        with billing_patch(total=None, recent=None):
            async with job_with_costs(test_engine, [(10.0, None)]):
                verdict = await budget.check_budget(profile_id=None, provider_id="anthropic")
        assert verdict.ok is True

    async def test_project_month_exactly_at_the_limit_is_refused(
        self, test_engine: AsyncEngine
    ) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 100.0)
        async with job_with_costs(test_engine, [(100.0, None)]):
            verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
        assert verdict.ok is False
        assert verdict.limit == "project_month"

    async def test_project_24h_counts_only_the_last_24_hours(
        self, test_engine: AsyncEngine
    ) -> None:
        _, _, baseline = await budget._ledger_totals()
        old = datetime.now(UTC) - timedelta(hours=25)
        with billing_patch(total=0.0, recent=0.0):
            async with job_with_costs(test_engine, [(500.0, old), (10.0, None)]):
                await set_admin_settings_row(test_engine, max_project_spend_24h_usd=baseline + 50.0)
                # The 25-hour-old row is outside the window.
                verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
                assert verdict.ok is True

                await set_admin_settings_row(test_engine, max_project_spend_24h_usd=baseline + 5.0)
                verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
        assert verdict.ok is False
        assert verdict.limit == "project_24h"

    async def test_a_null_project_limit_is_no_limit(self, test_engine: AsyncEngine) -> None:
        async with job_with_costs(test_engine, [(1000.0, None)]):
            verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
        assert verdict.ok is True

    async def test_the_ledger_is_read_live_at_each_check(self, test_engine: AsyncEngine) -> None:
        _, baseline, _ = await budget._ledger_totals()
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=baseline + 100.0)
        with billing_patch(total=10.0, recent=1.0):
            async with committed(test_engine) as session:
                job = await _job(session)
                try:
                    assert (
                        await budget.check_budget(profile_id=None, provider_id="bedrock")
                    ).ok is True
                    await _cost(session, job.id, 500.0)
                    verdict = await budget.check_budget(profile_id=None, provider_id="bedrock")
                finally:
                    await session.execute(delete(CostRecord).where(CostRecord.job_id == job.id))
                    await session.execute(delete(Job).where(Job.id == job.id))
                    await session.commit()
        assert verdict.ok is False
        assert verdict.limit == "project_month"


class TestBillingAccounts:
    def test_each_account_counts_once_at_the_higher_of_its_ledger_and_its_bill(self) -> None:
        ledger = {"a": (5.0, 1.0), "b": (7.0, 2.0), "c": (30.0, 3.0), "d": (4.0, 4.0)}
        billing = Billing(
            (
                AccountBill(("x",), "stub", ("a", "b"), _bill(20.0, 1.0)),
                AccountBill(("y",), "stub", ("c",), _bill(10.0, 10.0)),
            ),
            (UnbilledProfile("d", "stub", "no bill"),),
        )
        # Account x counts 20 and 3, y counts 30 and 10, d counts its ledger rows.
        assert budget._settled(ledger, billing) == (54.0, 17.0)

    def test_an_unreadable_bill_counts_its_profiles_ledger(self) -> None:
        billing = Billing((AccountBill(("x",), "stub", ("a", "b"), None, "down"),))
        assert budget._settled({"a": (5.0, 1.0), "b": (7.0, 2.0)}, billing) == (12.0, 3.0)

    def test_a_profile_alone_on_its_account_counts_the_bill_when_higher(self) -> None:
        billing = Billing((AccountBill(("x",), "stub", ("a",), _bill(40.0, 0.5)),))
        spend = budget._profile_spend("a", {"a": (5.0, 1.0)}, 0.0, billing)
        assert (spend.settled_month, spend.settled_24h) == (40.0, 1.0)
        assert spend.shared_account is False

    def test_a_profile_sharing_its_account_counts_its_ledger_alone(self) -> None:
        billing = Billing((AccountBill(("x",), "stub", ("a", "b"), _bill(40.0, 9.0)),))
        spend = budget._profile_spend("a", {"a": (5.0, 1.0)}, 0.0, billing)
        assert (spend.settled_month, spend.settled_24h) == (5.0, 1.0)
        assert spend.shared_account is True


async def test_the_spend_formatter_shows_cents_and_marks_sub_cent_spend() -> None:
    """The badge formatter shows cents, and a spend below one cent reads as
    less than a cent."""
    assert budget.format_spend(0.0) == "$0.00"
    assert budget.format_spend(0.004) == "<$0.01"
    assert budget.format_spend(0.01) == "$0.01"
    assert budget.format_spend(1.2345) == "$1.23"
