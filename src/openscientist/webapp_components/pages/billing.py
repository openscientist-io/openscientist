"""Billing and cost tracking panel."""

import logging
from typing import Any

from nicegui import ui
from sqlalchemy import Select, Text, func, select

from openscientist.admin_settings import current_admin_settings
from openscientist.billed_spend import Billing
from openscientist.budget import (
    ProfileLimits,
    ProfileSpend,
    check_budget,
    profile_limit_verdict,
    profile_spends,
    project_spend,
    warning_limit_reached,
)
from openscientist.database.models import CostRecord, ModelProfileChoice, User
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.settings import get_settings, model_profiles
from openscientist.webapp_components.components.common import (
    render_empty_state,
    render_stat_badges,
)
from openscientist.webapp_components.components.paged_table import PagedTable, TablePage
from openscientist.webapp_components.utils.permissions import AdminAccess, admin_access

logger = logging.getLogger(__name__)


async def render_billing_panel() -> None:
    """Render the billing panel (for use as an admin subtab)."""
    access = await admin_access()
    if access is None:
        return
    with ui.column().classes("w-full gap-6"):
        await _render_db_cost_section(access)
        await _render_user_cost_section(access)
        await _render_project_budget_section()
        await _render_profile_budget_section(access)


def _iteration_label(record: CostRecord) -> str:
    """Show the iteration, operation and any estimated provenance."""
    if record.operation_type.endswith("_estimated"):
        operation = record.operation_type.removesuffix("_estimated")
        prefix = f"{record.iteration} " if record.iteration is not None else ""
        return f"{prefix}{operation} estimated"
    if record.iteration is not None:
        return str(record.iteration)
    return record.operation_type if record.operation_type in ("report", "chat") else ""


_NO_COST_RECORDS = "No cost records yet. Costs are recorded per model call by the LLM proxy."

# Short headers and the dense prop keep the table inside its card at narrow
# widths; the table scrolls horizontally inside the card if it still overflows.
_COST_COLUMNS = [
    {"name": "job_id", "label": "Job", "field": "job_id", "align": "left"},
    {"name": "iteration", "label": "It.", "field": "iteration", "align": "right"},
    {"name": "model", "label": "Model", "field": "model", "align": "left"},
    {"name": "provider", "label": "Prov.", "field": "provider", "align": "left"},
    {"name": "input_tokens", "label": "In", "field": "input_tokens", "align": "right"},
    {"name": "output_tokens", "label": "Out", "field": "output_tokens", "align": "right"},
    {
        "name": "cache_read_tokens",
        "label": "Cache R",
        "field": "cache_read_tokens",
        "align": "right",
    },
    {
        "name": "cache_write_tokens",
        "label": "Cache W",
        "field": "cache_write_tokens",
        "align": "right",
    },
    {
        "name": "reasoning_tokens",
        "label": "Reason",
        "field": "reasoning_tokens",
        "align": "right",
    },
    {"name": "cost_usd", "label": "Cost", "field": "cost_usd", "align": "right"},
    {"name": "created_at", "label": "Date", "field": "created_at", "align": "left"},
]


def _cost_row(record: CostRecord) -> dict[str, Any]:
    return {
        "id": str(record.id),
        "job_id": "..." + str(record.job_id)[-8:] if record.job_id is not None else "Deleted job",
        "iteration": _iteration_label(record),
        "model": record.model,
        "provider": record.provider,
        "input_tokens": record.input_tokens,
        "output_tokens": record.output_tokens,
        "cache_read_tokens": record.cache_read_tokens,
        "cache_write_tokens": record.cache_write_tokens,
        "reasoning_tokens": record.reasoning_tokens,
        "cost_usd": f"${record.cost_usd:.4f}",
        "created_at": record.created_at.strftime("%Y-%m-%d %H:%M"),
    }


def _cost_records_query(search: str) -> Select[tuple[CostRecord]]:
    """The cost records whose job id, model or provider holds ``search``."""
    listed = select(CostRecord)
    if search:
        listed = listed.where(
            contains(CostRecord.job_id.cast(Text), search)
            | contains(CostRecord.model, search)
            | contains(CostRecord.provider, search)
        )
    return listed


async def _cost_record_page(search: str, offset: int, limit: int) -> TablePage | None:
    access = await admin_access()
    if access is None:
        return None
    listed = _cost_records_query(search)
    async with access.session() as session:
        total = await count_rows(session, listed)
        page = await session.execute(
            listed.order_by(CostRecord.created_at.desc(), CostRecord.id).offset(offset).limit(limit)
        )
        return TablePage([_cost_row(record) for record in page.scalars()], total)


async def _render_db_cost_section(access: AdminAccess) -> None:
    """The ledger's totals over every record, and its records a page at a time."""
    async with access.session() as session:
        totals = (
            await session.execute(
                select(
                    func.count(CostRecord.id),
                    func.coalesce(func.sum(CostRecord.input_tokens), 0),
                    func.coalesce(func.sum(CostRecord.output_tokens), 0),
                    func.coalesce(func.sum(CostRecord.cache_read_tokens), 0),
                    func.coalesce(func.sum(CostRecord.cache_write_tokens), 0),
                    func.coalesce(func.sum(CostRecord.reasoning_tokens), 0),
                    func.coalesce(func.sum(CostRecord.cost_usd), 0),
                )
            )
        ).one()
    (
        records,
        total_input,
        total_output,
        total_cache_read,
        total_cache_write,
        total_reasoning,
        cost,
    ) = totals

    if not records:
        render_empty_state(_NO_COST_RECORDS)
        return

    # Every bucket that cost_usd prices is shown, otherwise the cost per token
    # reads as nonsense: cached reads usually dominate an agentic run.
    render_stat_badges(
        [
            ("Total Cost", f"${cost:.4f}", "green"),
            ("Input Tokens", f"{total_input:,}", "blue"),
            ("Output Tokens", f"{total_output:,}", "orange"),
            ("Cache Read", f"{total_cache_read:,}", "purple"),
            ("Cache Write", f"{total_cache_write:,}", "teal"),
            ("Reasoning", f"{total_reasoning:,}", "pink"),
        ]
    )
    ledger = PagedTable(
        _cost_record_page,
        columns=_COST_COLUMNS,
        row_key="id",
        search_placeholder="Search cost records by job ID, model or provider",
        empty_message=_NO_COST_RECORDS,
        error_message="Failed to load the cost records. Check server logs.",
        dense=True,
    )
    await ledger.reload()


def _expenditure_by_user(search: str = "") -> Select[Any]:
    """Each user's lifetime spend, deleted users and unassigned records together,
    or only the users whose name or email holds ``search``."""
    listed = (
        select(
            CostRecord.user_id,
            User.name,
            User.email,
            func.sum(CostRecord.cost_usd).label("cost"),
        )
        .outerjoin(User, User.id == CostRecord.user_id)
        .group_by(CostRecord.user_id, User.name, User.email)
    )
    if search:
        listed = listed.where(contains(User.name, search) | contains(User.email, search))
    return listed


async def _expenditure_page(search: str, offset: int, limit: int) -> TablePage | None:
    access = await admin_access()
    if access is None:
        return None
    listed = _expenditure_by_user(search)
    async with access.session() as session:
        total = await count_rows(session, listed)
        page = await session.execute(
            listed.order_by(func.sum(CostRecord.cost_usd).desc(), CostRecord.user_id)
            .offset(offset)
            .limit(limit)
        )
        rows = [
            {
                "user_id": str(user_id) if user_id is not None else "",
                "user": f"{name} ({email})"
                if user_id is not None
                else "Deleted user or unassigned",
                "cost_usd": f"${cost:.4f}",
            }
            for user_id, name, email, cost in page
        ]
    return TablePage(rows, total)


async def _render_user_cost_section(access: AdminAccess) -> None:
    """Show each user's lifetime expenditure, including deleted jobs."""
    async with access.session() as session:
        spenders = await count_rows(session, _expenditure_by_user())
    if not spenders:
        return
    ui.label("Lifetime Expenditure by User").classes("text-h6")
    expenditure = PagedTable(
        _expenditure_page,
        columns=[
            {"name": "user", "label": "User", "field": "user", "align": "left"},
            {"name": "cost_usd", "label": "Cost", "field": "cost_usd", "align": "right"},
        ],
        row_key="user_id",
        search_placeholder="Search spenders by name or email",
        empty_message=_NO_COST_RECORDS,
        error_message="Failed to load the expenditure by user. Check server logs.",
        dense=True,
    )
    await expenditure.reload()


async def _render_project_budget_section() -> None:
    """The project spend and the verdict the budget enforcement acts on."""
    with ui.card().classes("w-full max-w-4xl os-density-card"):
        ui.label("Project Budget").classes("text-h6 mb-2")

        try:
            # The spend figures and the verdict the enforcement uses, from the
            # same check_budget the moments of spend call.
            spend = await project_spend()
            verdict = await check_budget(
                profile_id=None,
                provider_id=get_settings().provider.provider_id,
                include_unpriced=False,
            )
            admin = await current_admin_settings()

            with ui.row().classes("w-full gap-4 mb-2 flex-wrap"):
                # This calendar month
                with ui.card().classes("flex-1 min-w-40 os-density-card"):
                    ui.label(f"${spend.month:.2f}").classes("text-2xl text-primary")
                    ui.label("This Month (UTC)").classes("text-subtitle2 text-grey")

                # Last 24h
                with ui.card().classes("flex-1 min-w-40 os-density-card"):
                    ui.label(f"${spend.last_24h:.2f}").classes("text-2xl")
                    ui.label("Last 24 Hours").classes("text-subtitle2 text-grey")

            _render_billed_accounts(spend.billing)

            if not verdict.ok:
                with ui.card().classes("w-full bg-red-50 border border-red-300 mt-4 p-4"):
                    ui.label("Budget Limit Reached").classes(
                        "text-subtitle2 font-bold text-red-800 mb-2"
                    )
                    ui.label(f"⚠️ {verdict.message}").classes("text-sm text-red-600")
            elif warning_limit_reached(
                spend.last_24h,
                admin.warn_project_spend_24h_usd,
                admin.max_project_spend_24h_usd,
            ):
                warn = admin.warn_project_spend_24h_usd
                with ui.card().classes("w-full bg-yellow-50 border border-yellow-300 mt-4 p-4"):
                    ui.label("Budget Warning").classes(
                        "text-subtitle2 font-bold text-yellow-800 mb-2"
                    )
                    if warn is not None:
                        ui.label(
                            f"⚠️ Last 24 h spend ${spend.last_24h:.2f} is at or above the "
                            f"warning threshold ${warn:.2f}"
                        ).classes("text-sm text-yellow-600")

        except Exception as e:
            logger.warning("Cost tracking unavailable: %s", e)
            with ui.card().classes("w-full bg-yellow-50 border border-yellow-300 p-4"):
                ui.label("Cost Tracking Unavailable").classes(
                    "text-subtitle2 font-bold text-yellow-800 mb-2"
                )
                ui.label("Check provider configuration in .env").classes("text-sm text-gray-600")


def _render_billed_accounts(billing: Billing) -> None:
    """One card per billing account with the profiles it bills, and one per
    profile no bill reports on."""
    for account in billing.accounts:
        with ui.card().classes("w-full bg-gray-50 os-density-card"):
            ui.label(f"{account.provider_name} account").classes("text-subtitle2 font-bold")
            ui.label(f"Model profiles: {', '.join(account.profile_ids)}").classes("text-sm")
            if account.billed is None:
                ui.label(
                    f"The bill could not be read, so the ledger counts. {account.error}"
                ).classes("text-sm text-grey-6")
                continue
            ui.label(
                f"Billed {_billed_figure(account.billed.month_spend_usd)} this month, "
                f"{_billed_figure(account.billed.recent_spend_usd)} in the last 24 hours"
            ).classes("text-sm")
            if account.billed.data_lag_note:
                ui.label(account.billed.data_lag_note).classes("text-sm text-grey-6")
    for profile in billing.unbilled:
        with ui.card().classes("w-full bg-gray-50 os-density-card"):
            ui.label(f"{profile.provider_name}, model profile {profile.profile_id}").classes(
                "text-subtitle2 font-bold"
            )
            ui.label(profile.reason).classes("text-sm text-grey-6")


def _billed_figure(spend_usd: float | None) -> str:
    return "unknown" if spend_usd is None else f"${spend_usd:.2f}"


def _limit_figure(name: str, spent: float, limit: float | None) -> str:
    if limit is None:
        return f"{name} ${spent:.2f}, no limit"
    return f"{name} ${spent:.2f} of ${limit:.2f}"


async def _render_profile_budget_section(access: AdminAccess) -> None:
    """Each model profile's ledger spend against its own limits, with a card for
    each profile past a limit or past its warning."""
    with ui.card().classes("w-full max-w-4xl os-density-card"):
        ui.label("Model Profile Budgets").classes("text-h6 mb-2")
        try:
            spends = await profile_spends()
            async with access.session() as session:
                choices = {
                    choice.profile_id: choice
                    for choice in (await session.execute(select(ModelProfileChoice))).scalars()
                }
        except Exception as e:
            logger.warning("Model profile spend unavailable: %s", e)
            ui.label("Could not read the model profile spend. Check server logs.").classes(
                "text-sm text-gray-600"
            )
            return

        names = {profile.id: profile.label for profile in model_profiles()}
        profile_ids = [*names, *sorted((choices.keys() | spends.keys()) - names.keys())]
        reached: list[str] = []
        warnings: list[str] = []
        for profile_id in profile_ids:
            spend = spends.get(profile_id) or ProfileSpend(profile_id)
            limits = ProfileLimits.of(choices.get(profile_id))
            with ui.row().classes("w-full items-center gap-4 flex-wrap"):
                ui.label(names.get(profile_id, f"{profile_id} (not in the registry)")).classes(
                    "text-subtitle2 font-bold min-w-40"
                )
                ui.label(_limit_figure("Month", spend.month, limits.month)).classes("text-sm")
                ui.label(_limit_figure("24 h", spend.last_24h, limits.last_24h)).classes("text-sm")
                ui.label(
                    "Job cap none" if limits.job_cost is None else f"Job cap ${limits.job_cost:.2f}"
                ).classes("text-sm")
                if spend.shared_account:
                    ui.label("Ledger only, the account is shared").classes("text-sm text-grey-6")
            if verdict := profile_limit_verdict(spend, limits):
                reached.append(verdict.message or f"Model profile {profile_id} limit reached")
            elif limits.warn_24h is not None and warning_limit_reached(
                spend.last_24h, limits.warn_24h, limits.last_24h
            ):
                warnings.append(
                    f"Model profile {profile_id}: last 24 h spend ${spend.last_24h:.2f} is at "
                    f"or above the warning threshold ${limits.warn_24h:.2f}"
                )

        for message in reached:
            with ui.card().classes("w-full bg-red-50 border border-red-300 mt-4 p-4"):
                ui.label("Budget Limit Reached").classes(
                    "text-subtitle2 font-bold text-red-800 mb-2"
                )
                ui.label(f"⚠️ {message}").classes("text-sm text-red-600")
        for message in warnings:
            with ui.card().classes("w-full bg-yellow-50 border border-yellow-300 mt-4 p-4"):
                ui.label("Budget Warning").classes("text-subtitle2 font-bold text-yellow-800 mb-2")
                ui.label(f"⚠️ {message}").classes("text-sm text-yellow-600")
