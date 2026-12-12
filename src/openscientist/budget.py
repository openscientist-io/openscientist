"""The web's budget enforcement: a verdict against the cost ledger and the
providers' billed spend, read at each moment a new unit of work is allowed."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.admin_settings import current_admin_settings
from openscientist.billed_spend import Billing, read_billing
from openscientist.database.models import CostRecord, Job, ModelProfileChoice
from openscientist.database.session import get_admin_session
from openscientist.job.types import JobStatus
from openscientist.providers.base import CostInfo, month_start
from openscientist.providers.pricing import has_price
from openscientist.settings import get_settings

logger = logging.getLogger(__name__)

#: The providers a job may run on without the deployment's limits being able to
#: see its spend, exempt from the unpriced-model refusal.
SELF_HOSTED_PROVIDER_IDS = frozenset({"ollama", "vllm", "llamacpp"})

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


@dataclass(frozen=True)
class BudgetVerdict:
    """The outcome of one budget check, the limit it refused on and its message."""

    ok: bool
    limit: _limit | None
    message: str | None


@dataclass(frozen=True)
class ProjectSpend:
    """The project spend the enforcement compares against the project limits.

    Each settled figure sums, for every billing account, the higher of its
    profiles' ledger rows and its bill over the same window, the calendar
    month (UTC) or the last 24 hours, plus the ledger rows of every profile no
    bill reports on. The reserved figures are model calls still in flight.
    """

    settled_month: float
    settled_24h: float
    billing: Billing
    reserved_month: float = 0.0
    reserved_24h: float = 0.0

    @property
    def month(self) -> float:
        return self.settled_month + self.reserved_month

    @property
    def last_24h(self) -> float:
        return self.settled_24h + self.reserved_24h


def _higher(ledger: float, billed: float | None) -> float:
    return ledger if billed is None else max(ledger, billed)


def _settled(ledger: dict[str, tuple[float, float]], billing: Billing) -> tuple[float, float]:
    """The month's and the last 24 hours' spend over every profile, each
    account counted once at the higher of its profiles' ledger rows and its
    bill, and every profile on no account at its ledger rows."""
    month = recent = 0.0
    billed_profiles: set[str] = set()
    for account in billing.accounts:
        billed_profiles.update(account.profile_ids)
        rows = [ledger.get(profile_id, (0.0, 0.0)) for profile_id in account.profile_ids]
        bill = account.billed
        month += _higher(sum(row[0] for row in rows), bill.month_spend_usd if bill else None)
        recent += _higher(sum(row[1] for row in rows), bill.recent_spend_usd if bill else None)
    for profile_id, (profile_month, profile_recent) in ledger.items():
        if profile_id not in billed_profiles:
            month += profile_month
            recent += profile_recent
    return month, recent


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
    """A model profile's spend over the calendar month (UTC) and the last 24
    hours, and its model calls still in flight. ``billed`` is its account's
    bill while it is the only profile on that account, which then counts the
    higher of its ledger rows and the bill. A profile sharing its account
    counts its ledger rows alone."""

    profile_id: str
    ledger_month: float = 0.0
    ledger_24h: float = 0.0
    reserved: float = 0.0
    billed: CostInfo | None = None
    shared_account: bool = False

    @property
    def settled_month(self) -> float:
        return _higher(self.ledger_month, self.billed.month_spend_usd if self.billed else None)

    @property
    def settled_24h(self) -> float:
        return _higher(self.ledger_24h, self.billed.recent_spend_usd if self.billed else None)

    @property
    def month(self) -> float:
        return self.settled_month + self.reserved

    @property
    def last_24h(self) -> float:
        return self.settled_24h + self.reserved


def _profile_spend(
    profile_id: str, ledger: dict[str, tuple[float, float]], reserved: float, billing: Billing
) -> ProfileSpend:
    account = billing.account_of(profile_id)
    shared = account is not None and account.shared
    return ProfileSpend(
        profile_id,
        *ledger.get(profile_id, (0.0, 0.0)),
        reserved=reserved,
        billed=None if account is None or shared else account.billed,
        shared_account=shared,
    )


def profile_limit_verdict(spend: ProfileSpend, limits: ProfileLimits) -> BudgetVerdict | None:
    """The refusal of the profile's monthly or 24-hour limit, None while both admit
    more spend."""
    if limits.month is not None and spend.month >= limits.month:
        return BudgetVerdict(
            False,
            "profile_month",
            f"Model profile {spend.profile_id} monthly spend limit of ${limits.month:.2f} "
            f"reached: the profile has spent {_spent(spend.settled_month, spend.reserved)} "
            "this calendar month (UTC).",
        )
    if limits.last_24h is not None and spend.last_24h >= limits.last_24h:
        return BudgetVerdict(
            False,
            "profile_24h",
            f"Model profile {spend.profile_id} 24-hour spend limit of ${limits.last_24h:.2f} "
            f"reached: the profile has spent {_spent(spend.settled_24h, spend.reserved)} "
            "in the last 24 hours.",
        )
    return None


async def profile_limits(profile_id: str | None) -> ProfileLimits:
    """The limits the admin set on ``profile_id``, none for None."""
    if profile_id is None:
        return ProfileLimits()
    async with get_admin_session() as session:
        return ProfileLimits.of(await session.get(ModelProfileChoice, profile_id))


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
        ledger = await _profile_ledger(None, exclude_ids=pending.excluded)
        billing = await read_billing()
        month, recent = _settled(ledger, billing)
        return ProjectSpend(month, recent, billing, pending.total, pending.total)


async def profile_spends() -> dict[str, ProfileSpend]:
    """The spend of every profile with ledger rows since the month or the last 24
    hours began, with calls in flight, or in the registry, keyed by profile id."""
    from openscientist.llm_reservations import (
        _budget_guard,
        _flush_debt_locked,
        _pending_totals_locked,
    )

    async with _budget_guard():
        await _flush_debt_locked()
        pending = _pending_totals_locked(None)
        ledger = await _profile_ledger(None, exclude_ids=pending.excluded)
        billing = await read_billing()
    registry = {profile.id for profile in get_settings().model_profiles}
    return {
        profile_id: _profile_spend(
            profile_id, ledger, pending.by_profile.get(profile_id, 0.0), billing
        )
        for profile_id in ledger.keys() | pending.by_profile.keys() | registry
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
    24-hour limits count its ledger rows, or its account's bill when that is
    higher and the profile is the only one on the account."""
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
    job_ledger, _, _ = await _ledger_totals(job_id, exclude_ids=pending.excluded)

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

    project_limited = (
        admin.max_project_spend_month_usd is not None or admin.max_project_spend_24h_usd is not None
    )
    profile_limited = profile_id is not None and (
        limits.month is not None or limits.last_24h is not None
    )
    if not (project_limited or profile_limited):
        return BudgetVerdict(True, None, None)
    ledger = await _profile_ledger(
        None if project_limited else profile_id, exclude_ids=pending.excluded
    )
    billing = await read_billing()

    if project_limited:
        month, recent = _settled(ledger, billing)
        spend = ProjectSpend(month, recent, billing, pending.total, pending.total)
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

    if profile_id is None or not profile_limited:
        return BudgetVerdict(True, None, None)
    profile_spend = _profile_spend(
        profile_id, ledger, pending.by_profile.get(profile_id, 0.0), billing
    )
    return profile_limit_verdict(profile_spend, limits) or BudgetVerdict(True, None, None)
