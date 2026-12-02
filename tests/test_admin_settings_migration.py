"""The admin settings migration creates the row and history with their bounds,
and downgrades cleanly."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

_MIGRATION = (
    Path(__file__).parent.parent
    / "src/openscientist/database/migrations/versions"
    / "2026-10-31_1300_admin_settings.py"
)

_ADMIN_SETTINGS_COLUMNS = {
    "id",
    "max_job_cost_usd",
    "max_project_spend_month_usd",
    "max_project_spend_24h_usd",
    "warn_project_spend_24h_usd",
    "agent_cpu",
    "executor_cpu",
    "agent_memory_mib",
    "executor_memory_mib",
    "agent_timeout_seconds",
    "executor_timeout_seconds",
    "max_file_size_mb",
    "max_concurrent_jobs",
    "max_iterations",
    "scheduler_window_hours",
    "airgapped",
    "session_duration_days",
    "updated_at",
    "updated_by",
}
_CHANGE_COLUMNS = {"id", "changed_at", "changed_by", "setting", "old_value", "new_value"}

# NULL budgets mean no limit, 0 pauses new starts, and 1 day is the shortest session.
_VALID_ROW: dict[str, object] = {
    "max_job_cost_usd": None,
    "max_project_spend_month_usd": None,
    "max_project_spend_24h_usd": None,
    "warn_project_spend_24h_usd": None,
    "agent_cpu": 1e-9,
    "executor_cpu": 1e-9,
    "agent_memory_mib": 1,
    "executor_memory_mib": 1,
    "agent_timeout_seconds": 1,
    "executor_timeout_seconds": 1,
    "max_file_size_mb": 1,
    "max_concurrent_jobs": 0,
    "max_iterations": 1,
    "scheduler_window_hours": 1e-9,
    "airgapped": False,
    "session_duration_days": 1,
}

_INSERT = """
    INSERT INTO admin_settings (
        max_job_cost_usd, max_project_spend_month_usd, max_project_spend_24h_usd,
        warn_project_spend_24h_usd, agent_cpu, executor_cpu, agent_memory_mib,
        executor_memory_mib, agent_timeout_seconds, executor_timeout_seconds,
        max_file_size_mb, max_concurrent_jobs, max_iterations, scheduler_window_hours,
        airgapped, session_duration_days
    ) VALUES (
        :max_job_cost_usd, :max_project_spend_month_usd, :max_project_spend_24h_usd,
        :warn_project_spend_24h_usd, :agent_cpu, :executor_cpu, :agent_memory_mib,
        :executor_memory_mib, :agent_timeout_seconds, :executor_timeout_seconds,
        :max_file_size_mb, :max_concurrent_jobs, :max_iterations, :scheduler_window_hours,
        :airgapped, :session_duration_days
    )
"""


def _migration(path: Path = _MIGRATION) -> ModuleType:
    spec = importlib.util.spec_from_file_location("admin_settings", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _table_columns(connection: Connection, table: str) -> set[str] | None:
    rows = connection.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
        {"table": table},
    ).all()
    return None if not rows else {row.column_name for row in rows}


def _insert_row(connection: Connection, **overrides: object) -> None:
    connection.execute(text("DELETE FROM admin_settings"))
    connection.execute(text(_INSERT), {**_VALID_ROW, **overrides})


# A constraint violation aborts the transaction, so each violation rolls back
# to its own savepoint.
def _violates(connection: Connection, statement: str, params: dict[str, object] | None) -> None:
    with pytest.raises(IntegrityError):
        with connection.begin_nested():
            connection.execute(text(statement), params)


@pytest.mark.asyncio
async def test_downgrade_drops_both_tables_and_upgrade_creates_them(
    test_engine: AsyncEngine,
) -> None:
    module = _migration()
    monthly = _migration(_MIGRATION.with_name("2026-11-16_1200_monthly_project_spend.py"))
    cap = _migration(_MIGRATION.with_name("2026-11-20_1200_max_iterations_cap.py"))

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                cap.downgrade()
                monthly.downgrade()
                module.downgrade()
                assert _table_columns(connection, "admin_settings") is None
                assert _table_columns(connection, "admin_setting_changes") is None
                module.upgrade()
                monthly.upgrade()
                cap.upgrade()
                assert _table_columns(connection, "admin_settings") == _ADMIN_SETTINGS_COLUMNS
                assert _table_columns(connection, "admin_setting_changes") == _CHANGE_COLUMNS
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.asyncio
async def test_the_cap_migration_gives_an_existing_row_20_iterations(
    test_engine: AsyncEngine,
) -> None:
    """A deployment's row predates the cap, so the migration fills it with the
    default a fresh install seeds, and the check refuses a cap under 1."""
    cap = _migration(_MIGRATION.with_name("2026-11-20_1200_max_iterations_cap.py"))

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            _insert_row(connection)
            with Operations.context(MigrationContext.configure(connection)):
                cap.downgrade()
                assert "max_iterations" not in (_table_columns(connection, "admin_settings") or ())
                cap.upgrade()
            assert connection.scalar(text("SELECT max_iterations FROM admin_settings")) == 20
            with pytest.raises(IntegrityError, match="ck_admin_settings_max_iterations"):
                with connection.begin_nested():
                    connection.execute(text("UPDATE admin_settings SET max_iterations = 0"))
        finally:
            transaction.rollback()

    async with test_engine.connect() as connection:
        await connection.run_sync(run)


@pytest.mark.asyncio
async def test_monthly_migration_preserves_the_limit_and_its_constraint(
    test_engine: AsyncEngine,
) -> None:
    monthly = _migration(_MIGRATION.with_name("2026-11-16_1200_monthly_project_spend.py"))

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            _insert_row(connection)
            with Operations.context(MigrationContext.configure(connection)):
                monthly.downgrade()
                connection.execute(
                    text("UPDATE admin_settings SET max_project_spend_total_usd = 42.0")
                )
                monthly.upgrade()
            assert (
                connection.scalar(text("SELECT max_project_spend_month_usd FROM admin_settings"))
                == 42.0
            )
            with pytest.raises(
                IntegrityError, match="ck_admin_settings_max_project_spend_month_usd"
            ):
                with connection.begin_nested():
                    connection.execute(
                        text("UPDATE admin_settings SET max_project_spend_month_usd = -1.0")
                    )
        finally:
            transaction.rollback()

    async with test_engine.connect() as connection:
        await connection.run_sync(run)


@pytest.mark.asyncio
async def test_the_row_is_single(test_engine: AsyncEngine) -> None:
    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            _insert_row(connection)
            _violates(connection, _INSERT, _VALID_ROW)
            _violates(connection, "INSERT INTO admin_settings (id) VALUES (false)", None)
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.asyncio
async def test_the_bounds_accept_their_edges(test_engine: AsyncEngine) -> None:
    """A NULL budget, 0 concurrency, a 1 day session and 1 MiB of memory pass."""

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            _insert_row(connection)
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("max_job_cost_usd", 0.0),
        ("max_project_spend_month_usd", 0.0),
        ("max_project_spend_24h_usd", 0.0),
        ("warn_project_spend_24h_usd", 0.0),
        ("agent_cpu", 0.0),
        ("executor_cpu", 0.0),
        ("agent_memory_mib", 0),
        ("executor_memory_mib", 0),
        ("agent_timeout_seconds", 0),
        ("executor_timeout_seconds", 0),
        ("max_file_size_mb", 0),
        ("max_concurrent_jobs", -1),
        ("max_iterations", 0),
        ("scheduler_window_hours", 0.0),
        ("session_duration_days", 0),
    ],
)
@pytest.mark.asyncio
async def test_the_checks_reject_their_out_of_bounds_value(
    test_engine: AsyncEngine, column: str, value: object
) -> None:
    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            connection.execute(text("DELETE FROM admin_settings"))
            _violates(connection, _INSERT, {**_VALID_ROW, column: value})
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.asyncio
async def test_cost_visibility_migration_defaults_existing_rows_to_visible(
    test_engine: AsyncEngine,
) -> None:
    migration = _migration(_MIGRATION.with_name("2026-11-25_1200_job_cost_visibility.py"))

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                _insert_row(connection)
                migration.upgrade()
                assert connection.scalar(text("SELECT show_job_costs FROM admin_settings")) is True
                connection.execute(text("UPDATE admin_settings SET show_job_costs = false"))
                assert connection.scalar(text("SELECT show_job_costs FROM admin_settings")) is False
                migration.downgrade()
                assert "show_job_costs" not in (
                    _table_columns(connection, "admin_settings") or set()
                )
        finally:
            transaction.rollback()

    async with test_engine.connect() as connection:
        await connection.run_sync(run)


@pytest.mark.asyncio
async def test_update_settings_migration_defaults_and_bounds(test_engine: AsyncEngine) -> None:
    migration = _migration(_MIGRATION.with_name("2026-12-02_1200_update_settings.py"))

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                _insert_row(connection)
                migration.upgrade()
                row = connection.execute(
                    text(
                        "SELECT include_prereleases, update_feedback_wait_hours FROM admin_settings"
                    )
                ).one()
                assert tuple(row) == (False, 24.0)
                savepoint = connection.begin_nested()
                with pytest.raises(IntegrityError, match="ck_admin_settings_update_feedback"):
                    connection.execute(
                        text("UPDATE admin_settings SET update_feedback_wait_hours = 0")
                    )
                savepoint.rollback()
                migration.downgrade()
                columns = _table_columns(connection, "admin_settings") or set()
                assert {"include_prereleases", "update_feedback_wait_hours"}.isdisjoint(columns)
        finally:
            transaction.rollback()

    async with test_engine.connect() as connection:
        await connection.run_sync(run)
