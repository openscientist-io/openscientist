"""The migration adding the table search trigram indexes downgrades and upgrades cleanly."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

_MIGRATION = (
    Path(__file__).parent.parent
    / "src/openscientist/database/migrations/versions"
    / "2026-12-08_1200_table_search_indexes.py"
)

_INDEXES = {"ix_cost_records_search_trgm", "ix_user_feedback_message_trgm", "ix_api_keys_name_trgm"}


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("table_search_indexes", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _indexes(connection: Connection) -> set[str]:
    found = connection.execute(
        text("SELECT indexname FROM pg_indexes WHERE indexname = ANY(:names)"),
        {"names": list(_INDEXES)},
    )
    return set(found.scalars())


async def test_the_table_search_indexes_downgrade_and_upgrade(test_engine: AsyncEngine) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                assert _indexes(connection) == set()
                module.upgrade()
            assert _indexes(connection) == _INDEXES
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
