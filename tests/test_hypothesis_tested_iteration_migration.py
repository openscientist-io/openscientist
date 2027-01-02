"""The migration that adds ``hypotheses.tested_at_iteration`` leaves it
writable by the container role, and downgrades cleanly."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

_MIGRATION = (
    Path(__file__).parent.parent
    / "src/openscientist/database/migrations/versions"
    / "2027-01-02_1200_hypothesis_tested_iteration.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hypothesis_tested_iteration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _has_column(connection: Connection) -> bool:
    return bool(
        connection.execute(
            text(
                "SELECT EXISTS (SELECT FROM information_schema.columns"
                " WHERE table_name = 'hypotheses' AND column_name = 'tested_at_iteration')"
            )
        ).scalar_one()
    )


def _agent_may(connection: Connection, privilege: str) -> bool:
    return bool(
        connection.execute(
            text(
                "SELECT has_column_privilege("
                "'openscientist_agent', 'public.hypotheses', 'tested_at_iteration', :privilege)"
            ),
            {"privilege": privilege},
        ).scalar_one()
    )


@pytest.mark.asyncio
async def test_tested_at_iteration_upgrades_and_downgrades_cleanly(
    test_engine: AsyncEngine,
) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                assert not _has_column(connection)
                module.upgrade()
            assert _has_column(connection)
            assert all(
                _agent_may(connection, privilege) for privilege in ("SELECT", "INSERT", "UPDATE")
            )
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
