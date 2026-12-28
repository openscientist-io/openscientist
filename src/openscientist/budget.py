"""The web's budget enforcement: a verdict against the cost ledger and the
provider's billed spend, read at each moment a new unit of work is allowed."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin_settings import current_admin_settings
from openscientist.database.models import CostRecord, Job
from openscientist.database.session import get_admin_session
from openscientist.job.types import JobStatus
from openscientist.providers import provider_for
from openscientist.providers.base import CostInfo, month_start
from openscientist.providers.pricing import has_price
from openscientist.settings import get_settings

logger = logging.getLogger(__name__)

#: The providers a job may run on without the deployment's limits being able to
#: see its spend, exempt from the unpriced-model refusal.
SELF_HOSTED_PROVIDER_IDS = frozenset({"ollama", "vllm", "llamacpp"})

#: A provider's billed spend stays fresh for this long; the ledger is read live.
BILLING_TTL_SECONDS = 600

_limit = Literal["job_cap", "project_month", "project_24h", "unpriced_model"]
JOB_COST_LIMIT_REACHED = "Job cost limit of $"

_billed: CostInfo | None = None
_billed_at: float = 0.0


@dataclass(frozen=True)
class BudgetVerdict:
    """The outcome of one budget check, the limit it refused on and its message."""

    ok: bool
    limit: _limit | None
    message: str | None


@dataclass(frozen=True)
class ProjectSpend:
    """The project spend the enforcement compares against the project limits.

    Each settled figure is the higher of the ledger's and the provider's billed
    value over the same window, the calendar month (UTC) or the last 24 hours.
    None on the billing side means the provider reports no spend, so only the
    ledger counts. The reserved figures are model calls still in flight.
    """

    ledger_month: float
    ledger_24h: float
    billed: CostInfo | None
    reserved_month: float = 0.0
    reserved_24h: float = 0.0

    @property
    def settled_month(self) -> float:
        if self.billed is None or self.billed.month_spend_usd is None:
            return self.ledger_month
        return max(self.ledger_month, self.billed.month_spend_usd)

    @property
    def settled_24h(self) -> float:
        if self.billed is None or self.billed.recent_spend_usd is None:
            return self.ledger_24h
        return max(self.ledger_24h, self.billed.recent_spend_usd)

    @property
    def month(self) -> float:
        return self.settled_month + self.reserved_month

    @property
    def last_24h(self) -> float:
        return self.settled_24h + self.reserved_24h


async def _provider_billing() -> CostInfo | None:
    """The provider's billed spend, at most once every 10 minutes per process.

    A failed fetch counts the ledger only and is retried at the next check, so
    it is never cached.
    """
    global _billed, _billed_at
    now = time.monotonic()
    if _billed is not None and now - _billed_at < BILLING_TTL_SECONDS:
        return _billed
    try:
        info = await asyncio.to_thread(provider_for(get_settings().provider).get_cost_info)
    except Exception as e:
        logger.warning(
            "Could not fetch the provider's billed spend, counting the ledger only: %s", e
        )
        return None
    _billed, _billed_at = info, now
    return info


async def _ledger_totals(
    job_id: UUID | None = None, *, exclude_ids: tuple[UUID, ...] = ()
) -> tuple[float, float, float]:
    """The job's all-time spend, the calendar month's (UTC) and the last 24
    hours', read from one ledger snapshot."""
    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=24)
    async with get_admin_session() as session:
        statement = select(
            func.coalesce(func.sum(CostRecord.cost_usd).filter(CostRecord.job_id == job_id), 0.0),
            func.coalesce(
                func.sum(CostRecord.cost_usd).filter(CostRecord.created_at >= month_start(now)),
                0.0,
            ),
            func.coalesce(
                func.sum(CostRecord.cost_usd).filter(CostRecord.created_at > cutoff), 0.0
            ),
        )
        if exclude_ids:
            statement = statement.where(CostRecord.id.not_in(exclude_ids))
        job_total, month, recent = (await session.execute(statement)).one()
    return (
        0.0 if job_total is None else float(job_total),
        0.0 if month is None else float(month),
        0.0 if recent is None else float(recent),
    )


def format_spend(spend_usd: float) -> str:
    """The spend figure the badges show: $0.00 for nothing, <$0.01 below one
    cent, $1.23 otherwise."""
    if spend_usd <= 0:
        return "$0.00"
    if spend_usd < 0.01:
        return "<$0.01"
    return f"${spend_usd:.2f}"


async def job_spends(session: AsyncSession, job_ids: Sequence[UUID]) -> dict[UUID, float]:
    """Each job's spend from the cost ledger the session's RLS admits, one
    grouped query for all the ids, 0 for a job without cost rows."""
    if not job_ids:
        return {}
    result = await session.execute(
        select(CostRecord.job_id, func.sum(CostRecord.cost_usd))
        .where(CostRecord.job_id.in_(list(job_ids)))
        .group_by(CostRecord.job_id)
    )
    sums = {job_id: 0.0 if total is None else float(total) for job_id, total in result.all()}
    return {job_id: sums.get(job_id, 0.0) for job_id in job_ids}


async def owned_jobs_spend(session: AsyncSession, owner_id: UUID) -> float:
    """The spend on every job ``owner_id`` owns, from the cost ledger the
    session's RLS admits."""
    # The ledger's RLS subplans push the estimated cost past jit_above_cost,
    # and compiling the plan takes several times longer than running it.
    await session.execute(text("SET LOCAL jit = off"))
    total = await session.scalar(
        select(func.sum(CostRecord.cost_usd)).where(
            CostRecord.job_id.in_(select(Job.id).where(Job.owner_id == owner_id))
        )
    )
    return 0.0 if total is None else float(total)


async def project_spend() -> ProjectSpend:
    """The project spend the project limits compare against."""
    from openscientist.llm_reservations import (
        _budget_guard,
        _flush_debt_locked,
        _pending_totals_locked,
    )

    async with _budget_guard():
        await _flush_debt_locked()
        # Calls still in flight are spend of the current month and day.
        _, pending, pending_recent, excluded = _pending_totals_locked(None)
        _, month, recent = await _ledger_totals(exclude_ids=excluded)
        return ProjectSpend(
            ledger_month=month,
            ledger_24h=recent,
            billed=await _provider_billing(),
            reserved_month=pending,
            reserved_24h=pending_recent,
        )


def warning_limit_reached(spend_24h: float, warn: float | None, hard: float | None) -> bool:
    """The billing page's 24-hour warning card: at or above the warning
    threshold and below the hard 24-hour limit."""
    return warn is not None and spend_24h >= warn and (hard is None or spend_24h < hard)


async def unpriced_model_violation(*, provider_id: str, model: str | None) -> BudgetVerdict | None:
    """The refusal of a model the price table does not know, or None when the
    call may go through. Applied while any spend limit is set, so the job-start
    and chat checks and the LLM proxy share it, and self-hosted providers stay
    exempt because their spend is the deployment's own hardware."""
    if model is None:
        return None
    # The price table and the provider are checked first, so a priced call
    # never reads the admin row.
    if provider_id.lower() in SELF_HOSTED_PROVIDER_IDS or has_price(model):
        return None
    admin = await current_admin_settings()
    any_limit = (
        admin.max_job_cost_usd is not None
        or admin.max_project_spend_month_usd is not None
        or admin.max_project_spend_24h_usd is not None
        or admin.warn_project_spend_24h_usd is not None
    )
    if not any_limit:
        return None
    return BudgetVerdict(
        False,
        "unpriced_model",
        f"Model {model} has no known price, so the budget cannot be enforced.",
    )


async def check_budget(
    *,
    job_id: UUID | None = None,
    provider_id: str,
    model: str | None = None,
    include_unpriced: bool = False,
) -> BudgetVerdict:
    """Check limits against durable spend, outstanding reservations and debt."""
    from openscientist.llm_reservations import _budget_guard

    async with _budget_guard():
        return await _check_budget_locked(
            job_id=job_id,
            provider_id=provider_id,
            model=model,
            include_unpriced=include_unpriced,
        )


def _spent(settled: float, reserved: float) -> str:
    if reserved <= 0:
        return f"${settled:.2f}"
    return f"${settled:.2f}, with ${reserved:.2f} more in model calls still running"


async def _in_report_phase(job_id: UUID) -> bool:
    async with get_admin_session() as session:
        status = await session.scalar(select(Job.status).where(Job.id == job_id))
    return status == JobStatus.GENERATING_REPORT


async def _check_budget_locked(
    *,
    job_id: UUID | None = None,
    provider_id: str,
    model: str | None = None,
    include_unpriced: bool = False,
) -> BudgetVerdict:
    """A limit is reached once the spend before the call, ledger plus calls in
    flight, is at or over it. The job cap leaves out the report phase, so a job
    that spent its cap still writes its report."""
    from openscientist.llm_reservations import _flush_debt_locked, _pending_totals_locked

    await _flush_debt_locked()
    if include_unpriced:
        violation = await unpriced_model_violation(provider_id=provider_id, model=model)
        if violation is not None:
            return violation

    admin = await current_admin_settings()

    pending_job, pending, pending_recent, excluded = _pending_totals_locked(job_id)
    job_ledger, month, recent = await _ledger_totals(job_id, exclude_ids=excluded)

    if (
        job_id is not None
        and admin.max_job_cost_usd is not None
        and job_ledger + pending_job >= admin.max_job_cost_usd
        and not await _in_report_phase(job_id)
    ):
        return BudgetVerdict(
            False,
            "job_cap",
            f"{JOB_COST_LIMIT_REACHED}{admin.max_job_cost_usd:.2f} reached: "
            f"the job has spent {_spent(job_ledger, pending_job)}.",
        )

    if admin.max_project_spend_month_usd is None and admin.max_project_spend_24h_usd is None:
        return BudgetVerdict(True, None, None)

    spend = ProjectSpend(
        ledger_month=month,
        ledger_24h=recent,
        billed=await _provider_billing(),
        reserved_month=pending,
        reserved_24h=pending_recent,
    )
    if (
        admin.max_project_spend_month_usd is not None
        and spend.month >= admin.max_project_spend_month_usd
    ):
        return BudgetVerdict(
            False,
            "project_month",
            f"Project monthly spend limit of ${admin.max_project_spend_month_usd:.2f} reached: "
            f"the project has spent {_spent(spend.settled_month, spend.reserved_month)} "
            "this calendar month (UTC).",
        )
    if (
        admin.max_project_spend_24h_usd is not None
        and spend.last_24h >= admin.max_project_spend_24h_usd
    ):
        return BudgetVerdict(
            False,
            "project_24h",
            f"Project 24-hour spend limit of ${admin.max_project_spend_24h_usd:.2f} reached: "
            f"the project has spent {_spent(spend.settled_24h, spend.reserved_24h)} "
            "in the last 24 hours.",
        )
    return BudgetVerdict(True, None, None)
