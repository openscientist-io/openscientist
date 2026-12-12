"""Tests for the billing panel's cost-record rendering.

The panel is the only reader of ``cost_records``, and it went stale once already:
it showed input and output while ``cost_usd`` priced all five buckets, so the
displayed cost per token was incoherent and the dominant bucket was invisible.
The buckets it surfaces are pinned here.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from nicegui import ui
from nicegui.client import Client
from nicegui.page import page
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openscientist.billed_spend import AccountBill, Billing, UnbilledProfile
from openscientist.database.models import CostRecord
from openscientist.providers.base import CostInfo
from openscientist.webapp_components.pages import billing
from openscientist.webapp_components.utils import permissions
from openscientist.webapp_components.utils.permissions import AdminAccess

_PRICED_BUCKETS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


def _record(
    *,
    iteration: int | None = None,
    operation_type: str = "discovery",
    **buckets: int,
) -> CostRecord:
    return CostRecord(
        id=uuid4(),
        job_id=None,
        created_at=datetime(2026, 8, 15, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 8, 15, 12, 0, tzinfo=UTC),
        iteration=iteration,
        model_profile_id="default",
        operation_type=operation_type,
        provider="anthropic",
        model="claude-opus-4-6",
        cost_usd=21.75,
        **buckets,
    )


async def _render(
    engine: AsyncEngine, records: Sequence[CostRecord]
) -> tuple[list[tuple[str, str | int, str]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Run the real section over a ledger holding only ``records``, newest first
    in the order given, capturing its badges and its table's columns and rows."""
    newest = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
    for index, record in enumerate(records):
        record.created_at = newest - timedelta(minutes=index)
    async with AsyncSession(engine) as db:
        await db.execute(delete(CostRecord))
        db.add_all(records)
        await db.commit()
    badges: list[tuple[str, str | int, str]] = []
    client = Client(page("/"))
    try:
        with (
            client,
            patch.object(permissions, "revalidate_admin_session", AsyncMock(return_value=True)),
            patch.object(billing, "render_stat_badges", lambda stats: badges.extend(stats)),
        ):
            await billing._render_db_cost_section(AdminAccess())
        [table] = [element for element in client.elements.values() if isinstance(element, ui.table)]
        return badges, table.columns, table.rows
    finally:
        client.delete()
        async with AsyncSession(engine) as db:
            await db.execute(delete(CostRecord))
            await db.commit()


async def test_totals_badges_cover_every_priced_bucket(test_engine: AsyncEngine) -> None:
    """A badge row that stops at input and output cannot explain ``cost_usd``."""
    badges, _, _ = await _render(
        test_engine,
        [
            _record(
                input_tokens=500_000,
                output_tokens=100_000,
                cache_read_tokens=2_000_000,
                cache_write_tokens=200_000,
                reasoning_tokens=40,
            ),
            _record(
                input_tokens=1,
                output_tokens=2,
                cache_read_tokens=3,
                cache_write_tokens=4,
                reasoning_tokens=5,
            ),
        ],
    )

    assert dict((label, value) for label, value, _color in badges) == {
        "Total Cost": "$43.5000",
        "Input Tokens": "500,001",
        "Output Tokens": "100,002",
        "Cache Read": "2,000,003",
        "Cache Write": "200,004",
        "Reasoning": "45",
    }


async def test_per_record_table_carries_every_priced_bucket(test_engine: AsyncEngine) -> None:
    record = _record(
        input_tokens=500_000,
        output_tokens=100_000,
        cache_read_tokens=2_000_000,
        cache_write_tokens=200_000,
        reasoning_tokens=40,
    )

    _, columns, rows = await _render(test_engine, [record])

    assert [column["field"] for column in columns] == [
        "job_id",
        "iteration",
        "model",
        "provider",
        *_PRICED_BUCKETS,
        "cost_usd",
        "created_at",
    ]
    row = rows[0]
    assert [row[bucket] for bucket in _PRICED_BUCKETS] == [
        500_000,
        100_000,
        2_000_000,
        200_000,
        40,
    ]


async def test_the_iteration_column_names_the_phase_each_record_covers(
    test_engine: AsyncEngine,
) -> None:
    """A per-iteration record shows its number, the report its name, and a
    whole-run record nothing, so the table explains where each cost went."""
    records = [
        _record(
            iteration=2,
            input_tokens=1,
            output_tokens=2,
            cache_read_tokens=3,
            cache_write_tokens=4,
            reasoning_tokens=5,
        ),
        _record(
            operation_type="report",
            input_tokens=6,
            output_tokens=7,
            cache_read_tokens=8,
            cache_write_tokens=9,
            reasoning_tokens=10,
        ),
        _record(
            input_tokens=11,
            output_tokens=12,
            cache_read_tokens=13,
            cache_write_tokens=14,
            reasoning_tokens=15,
        ),
    ]

    _, _, rows = await _render(test_engine, records)

    assert [row["iteration"] for row in rows] == ["2", "report", ""]


def _panel_ui_mock() -> MagicMock:
    """A NiceGUI stand-in whose container elements serve as context managers."""

    def factory(*_args: object, **_kwargs: object) -> MagicMock:
        element = MagicMock()
        element.__enter__ = MagicMock(return_value=element)
        element.__exit__ = MagicMock(return_value=False)
        element.classes.return_value = element
        return element

    mock = MagicMock()
    for name in ("card", "column", "row", "element"):
        setattr(mock, name, factory)
    return mock


def _account(profile_ids: tuple[str, ...], total: float, recent: float) -> Billing:
    """One Fake account billing ``profile_ids``, the billing boundary the page reads."""
    info = CostInfo(
        provider_name="Fake",
        month_spend_usd=total,
        recent_spend_usd=recent,
        recent_period_hours=24,
    )
    return Billing((AccountBill(("fake", "1"), "Fake", profile_ids, info),))


_UNBILLED = Billing(unbilled=(UnbilledProfile("default", "Fake", "No bill is read for it."),))


async def _ledger_job(engine: AsyncEngine, cost: float, profile_id: str = "default") -> UUID:
    """One ledger row on ``profile_id``; the test deletes the job when done."""
    from openscientist.database.models import Job

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        job = Job(research_question="Q?", model_profile_id=profile_id)
        session.add(job)
        await session.commit()
        await session.refresh(job)
        session.add(
            CostRecord(
                job_id=job.id,
                model_profile_id=profile_id,
                operation_type="discovery",
                provider="anthropic",
                model="m",
                input_tokens=1,
                output_tokens=1,
                cost_usd=cost,
            )
        )
        await session.commit()
        return job.id


async def _delete_job(engine: AsyncEngine, job_id: UUID) -> None:
    from openscientist.database.models import Job

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        await session.execute(delete(CostRecord).where(CostRecord.job_id == job_id))
        await session.execute(delete(Job).where(Job.id == job_id))
        await session.commit()


async def _render_panel_labels(billing_state: Billing) -> list[str]:
    """Render the real panel and collect the labels it builds."""
    from openscientist import budget

    mock_ui = _panel_ui_mock()
    with (
        patch.object(permissions, "revalidate_admin_session", AsyncMock(return_value=True)),
        patch.object(billing, "render_stat_badges", MagicMock()),
        patch.object(billing, "render_empty_state", MagicMock()),
        patch.object(budget, "read_billing", AsyncMock(return_value=billing_state)),
        patch.object(billing, "ui", mock_ui),
        patch.object(billing, "PagedTable", MagicMock(return_value=MagicMock(reload=AsyncMock()))),
    ):
        await billing.render_billing_panel()
    return [c.args[0] for c in mock_ui.label.call_args_list if c.args]


async def test_project_section_shows_the_enforcement_figures_and_verdict(
    test_engine: AsyncEngine,
) -> None:
    """The page shows the higher of the ledger and the billed spend, and the
    verdict the enforcement acts on."""
    from tests.admin_row import reset_admin_settings_row, set_admin_settings_row

    job_id = None
    try:
        job_id = await _ledger_job(test_engine, 10.0)
        await set_admin_settings_row(test_engine, max_project_spend_month_usd=100.0)
        labels = await _render_panel_labels(_account(("default",), total=500.0, recent=50.0))
        assert "$500.00" in labels
        assert "$50.00" in labels
        assert "Budget Limit Reached" in labels
        assert any("Project monthly spend limit of $100.00" in label for label in labels)
        assert "Fake account" in labels
        assert "Model profiles: default" in labels
        assert "Billed $500.00 this month, $50.00 in the last 24 hours" in labels
    finally:
        await reset_admin_settings_row(test_engine)
        if job_id is not None:
            await _delete_job(test_engine, job_id)


async def test_project_section_shows_the_24h_warning_card(test_engine: AsyncEngine) -> None:
    """At or above the warning threshold and below the hard 24 h limit, the
    page warns without refusing."""
    from tests.admin_row import reset_admin_settings_row, set_admin_settings_row

    job_id = None
    try:
        job_id = await _ledger_job(test_engine, 10.0)
        await set_admin_settings_row(
            test_engine, max_project_spend_24h_usd=100.0, warn_project_spend_24h_usd=40.0
        )
        labels = await _render_panel_labels(_account(("default",), total=60.0, recent=50.0))
        assert "Budget Warning" in labels
        assert any("warning threshold $40.00" in label for label in labels)
        assert "Budget Limit Reached" not in labels
    finally:
        await reset_admin_settings_row(test_engine)
        if job_id is not None:
            await _delete_job(test_engine, job_id)


async def test_project_section_counts_the_ledger_of_a_profile_no_bill_reports_on(
    test_engine: AsyncEngine,
) -> None:
    from tests.admin_row import reset_admin_settings_row, set_admin_settings_row

    job_id = None
    try:
        job_id = await _ledger_job(test_engine, 10.0)
        await set_admin_settings_row(test_engine)
        labels = await _render_panel_labels(_UNBILLED)
        assert "$10.00" in labels
        assert "Fake, model profile default" in labels
        assert "No bill is read for it." in labels
        assert "Budget Limit Reached" not in labels
        assert "Budget Warning" not in labels
    finally:
        await reset_admin_settings_row(test_engine)
        if job_id is not None:
            await _delete_job(test_engine, job_id)


async def test_profile_section_shows_each_profiles_spend_and_cards(
    test_engine: AsyncEngine,
) -> None:
    """Each profile's spend against its own limits, a warning card for the
    profile past its warning and a limit card for the profile past a limit.
    Profiles sharing one account count their own ledger rows, not its bill."""
    from tests.admin_row import reset_admin_settings_row, set_model_profile_choice

    job_ids: list[UUID] = []
    try:
        job_ids.append(await _ledger_job(test_engine, 10.0, "default"))
        job_ids.append(await _ledger_job(test_engine, 30.0, "capped"))
        await set_model_profile_choice(
            test_engine, "default", max_spend_24h_usd=20.0, warn_spend_24h_usd=5.0
        )
        await set_model_profile_choice(
            test_engine, "capped", max_spend_month_usd=25.0, max_job_cost_usd=40.0
        )
        labels = await _render_panel_labels(
            _account(("default", "capped"), total=999.0, recent=999.0)
        )
        assert "Model Profile Budgets" in labels
        assert "Month $30.00 of $25.00" in labels
        assert "24 h $10.00 of $20.00" in labels
        assert "Job cap $40.00" in labels
        assert (
            "⚠️ Model profile default: last 24 h spend $10.00 is at or above the warning "
            "threshold $5.00"
        ) in labels
        assert any(
            label.startswith("⚠️ Model profile capped monthly spend limit of $25.00 reached")
            for label in labels
        )
        assert labels.count("Ledger only, the account is shared") == 2
    finally:
        await reset_admin_settings_row(test_engine)
        for job_id in job_ids:
            await _delete_job(test_engine, job_id)


async def test_a_chat_record_is_labelled_chat(test_engine: AsyncEngine) -> None:
    record = _record(
        input_tokens=1,
        output_tokens=1,
        cache_read_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
    )
    record.operation_type = "chat"

    _, _, rows = await _render(test_engine, [record])

    assert rows[0]["iteration"] == "chat"


async def test_estimated_records_show_operation_and_provenance(test_engine: AsyncEngine) -> None:
    records = [
        _record(
            operation_type=f"{operation}_estimated",
            iteration=3 if operation == "discovery" else None,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            reasoning_tokens=0,
        )
        for operation in ("discovery", "chat", "report")
    ]
    _, _, rows = await _render(test_engine, records)
    assert [row["iteration"] for row in rows] == [
        "3 discovery estimated",
        "chat estimated",
        "report estimated",
    ]
