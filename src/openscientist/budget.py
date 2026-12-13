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

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin_settings import current_admin_settings
from openscientist.database.models import CostRecord, Job, ModelProfileChoice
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

_limit = Literal[
    "job_cap",
    "project_month",
    "project_24h",
    "profile_job_cap",
    "profile_month",
    "profile_24h",
    "unpriced_model",
]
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


@dataclass(frozen=True)
class ProfileLimits:
    """A model profile's own limits, each None for no limit."""

    job_cost: float | None = None
    month: float | None = None
    last_24h: float | None = None
    warn_24h: float | None = None

    @classmethod
    def of(cls, choice: ModelProfileChoice | None) -> ProfileLimits:
        """The limits stored in ``choice``, none for a profile without a row."""
        if choice is None:
            return cls()
        return cls(
            job_cost=choice.max_job_cost_usd,
            month=choice.max_spend_month_usd,
            last_24h=choice.max_spend_24h_usd,
            warn_24h=choice.warn_spend_24h_usd,
        )

    @property
    def any_set(self) -> bool:
        return any(
            limit is not None for limit in (self.job_cost, self.month, self.last_24h, self.warn_24h)
        )


@dataclass(frozen=True)
class ProfileSpend:
    """A model profile's ledger spend over the calendar month (UTC) and the last
    24 hours, and its model calls still in flight."""

    profile_id: str
    ledger_month: float = 0.0
    ledger_24h: float = 0.0
    reserved: float = 0.0

    @property
    def month(self) -> float:
        return self.ledger_month + self.reserved

    @property
    def last_24h(self) -> float:
        return self.ledger_24h + self.reserved


def profile_limit_verdict(spend: ProfileSpend, limits: ProfileLimits) -> BudgetVerdict | None:
    """The refusal of the profile's monthly or 24-hour limit, None while both admit
    more spend."""
    if limits.month is not None and spend.month >= limits.month:
        return BudgetVerdict(
            False,
            "profile_month",
            f"Model profile {spend.profile_id} monthly spend limit of ${limits.month:.2f} "
            f"reached: the profile has spent {_spent(spend.ledger_month, spend.reserved)} "
            "this calendar month (UTC).",
        )
    if limits.last_24h is not None and spend.last_24h >= limits.last_24h:
        return BudgetVerdict(
            False,
            "profile_24h",
            f"Model profile {spend.profile_id} 24-hour spend limit of ${limits.last_24h:.2f} "
            f"reached: the profile has spent {_spent(spend.ledger_24h, spend.reserved)} "
            "in the last 24 hours.",
        )
    return None


async def profile_limits(profile_id: str | None) -> ProfileLimits:
    """The limits the admin set on ``profile_id``, none for None."""
    if profile_id is None:
        return ProfileLimits()
    async with get_admin_session() as session:
        return ProfileLimits.of(await session.get(ModelProfileChoice, profile_id))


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


async def _profile_ledger(
    profile_id: str | None, *, exclude_ids: tuple[UUID, ...] = ()
) -> dict[str, tuple[float, float]]:
    """Each profile's spend over the calendar month (UTC) and the last 24 hours,
    only ``profile_id``'s unless it is None."""
    now = datetime.now(UTC)
    start, cutoff = month_start(now), now - timedelta(hours=24)
    statement = (
        select(
            CostRecord.model_profile_id,
            func.coalesce(
                func.sum(CostRecord.cost_usd).filter(CostRecord.created_at >= start), 0.0
            ),
            func.coalesce(
                func.sum(CostRecord.cost_usd).filter(CostRecord.created_at > cutoff), 0.0
            ),
        )
        .where(CostRecord.created_at >= min(start, cutoff))
        .group_by(CostRecord.model_profile_id)
    )
    if profile_id is not None:
        statement = statement.where(CostRecord.model_profile_id == profile_id)
    if exclude_ids:
        statement = statement.where(CostRecord.id.not_in(exclude_ids))
    async with get_admin_session() as session:
        rows = (await session.execute(statement)).all()
    return {profile: (float(month), float(recent)) for profile, month, recent in rows}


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
        pending = _pending_totals_locked(None)
        _, month, recent = await _ledger_totals(exclude_ids=pending.excluded)
        return ProjectSpend(
            ledger_month=month,
            ledger_24h=recent,
            billed=await _provider_billing(),
            reserved_month=pending.total,
            reserved_24h=pending.total,
        )


async def profile_spends() -> dict[str, ProfileSpend]:
    """The spend of every profile with ledger rows since the month or the last 24
    hours began, or with calls in flight, keyed by profile id."""
    from openscientist.llm_reservations import (
        _budget_guard,
        _flush_debt_locked,
        _pending_totals_locked,
    )

    async with _budget_guard():
        await _flush_debt_locked()
        pending = _pending_totals_locked(None)
        ledger = await _profile_ledger(None, exclude_ids=pending.excluded)
    return {
        profile_id: ProfileSpend(
            profile_id,
            *ledger.get(profile_id, (0.0, 0.0)),
            reserved=pending.by_profile.get(profile_id, 0.0),
        )
        for profile_id in ledger.keys() | pending.by_profile.keys()
    }


def warning_limit_reached(spend_24h: float, warn: float | None, hard: float | None) -> bool:
    """The billing page's 24-hour warning card: at or above the warning
    threshold and below the hard 24-hour limit."""
    return warn is not None and spend_24h >= warn and (hard is None or spend_24h < hard)


async def unpriced_model_violation(
    *, provider_id: str, model: str | None, profile_id: str | None
) -> BudgetVerdict | None:
    """The refusal of a model the price table does not know, or None when the
    call may go through. Applied while any deployment limit or any limit of
    ``profile_id`` is set, so the job-start and chat checks and the LLM proxy
    share it, and self-hosted providers stay exempt because their spend is the
    deployment's own hardware."""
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
        or (await profile_limits(profile_id)).any_set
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
    profile_id: str | None,
    provider_id: str,
    model: str | None = None,
    include_unpriced: bool = False,
) -> BudgetVerdict:
    """Check the deployment's limits and those of ``profile_id``, None for the
    deployment's alone, against durable spend, outstanding reservations and debt."""
    from openscientist.llm_reservations import _budget_guard

    async with _budget_guard():
        return await _check_budget_locked(
            job_id=job_id,
            profile_id=profile_id,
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
    profile_id: str | None,
    provider_id: str,
    model: str | None = None,
    include_unpriced: bool = False,
) -> BudgetVerdict:
    """A limit is reached once the spend before the call, ledger plus calls in
    flight, is at or over it. The job stops at the lower of the deployment's
    and the profile's job cap, which leaves out the report phase, so a job that
    spent its cap still writes its report. The profile's own monthly and
    24-hour limits count its ledger rows alone."""
    from openscientist.llm_reservations import _flush_debt_locked, _pending_totals_locked

    await _flush_debt_locked()
    if include_unpriced:
        violation = await unpriced_model_violation(
            provider_id=provider_id, model=model, profile_id=profile_id
        )
        if violation is not None:
            return violation

    admin = await current_admin_settings()
    limits = await profile_limits(profile_id)

    pending = _pending_totals_locked(job_id)
    job_ledger, month, recent = await _ledger_totals(job_id, exclude_ids=pending.excluded)

    if job_id is not None:
        cap: float | None = admin.max_job_cost_usd
        cap_limit: _limit = "job_cap"
        if limits.job_cost is not None and (cap is None or limits.job_cost < cap):
            cap, cap_limit = limits.job_cost, "profile_job_cap"
        if (
            cap is not None
            and job_ledger + pending.job >= cap
            and not await _in_report_phase(job_id)
        ):
            spent = _spent(job_ledger, pending.job)
            if cap_limit == "job_cap":
                message = f"{JOB_COST_LIMIT_REACHED}{cap:.2f} reached: the job has spent {spent}."
            else:
                message = (
                    f"Model profile {profile_id} job cost limit of ${cap:.2f} reached: "
                    f"the job has spent {spent}."
                )
            return BudgetVerdict(False, cap_limit, message)

    if admin.max_project_spend_month_usd is not None or admin.max_project_spend_24h_usd is not None:
        spend = ProjectSpend(
            ledger_month=month,
            ledger_24h=recent,
            billed=await _provider_billing(),
            reserved_month=pending.total,
            reserved_24h=pending.total,
        )
        if (
            admin.max_project_spend_month_usd is not None
            and spend.month >= admin.max_project_spend_month_usd
        ):
            return BudgetVerdict(
                False,
                "project_month",
                f"Project monthly spend limit of ${admin.max_project_spend_month_usd:.2f} "
                f"reached: the project has spent "
                f"{_spent(spend.settled_month, spend.reserved_month)} this calendar month (UTC).",
            )
        if (
            admin.max_project_spend_24h_usd is not None
            and spend.last_24h >= admin.max_project_spend_24h_usd
        ):
            return BudgetVerdict(
                False,
                "project_24h",
                f"Project 24-hour spend limit of ${admin.max_project_spend_24h_usd:.2f} "
                f"reached: the project has spent "
                f"{_spent(spend.settled_24h, spend.reserved_24h)} in the last 24 hours.",
            )

    if profile_id is None or (limits.month is None and limits.last_24h is None):
        return BudgetVerdict(True, None, None)
    ledger = await _profile_ledger(profile_id, exclude_ids=pending.excluded)
    profile_spend = ProfileSpend(
        profile_id,
        *ledger.get(profile_id, (0.0, 0.0)),
        reserved=pending.by_profile.get(profile_id, 0.0),
    )
    return profile_limit_verdict(profile_spend, limits) or BudgetVerdict(True, None, None)
