"""The feedback message bounds keep stored messages and refuse new ones outside them."""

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
    / "2026-12-15_1200_feedback_message_bounds.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("feedback_message_bounds", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _insert(connection: Connection, message: str) -> None:
    connection.execute(text("INSERT INTO user_feedback (message) VALUES (:m)"), {"m": message})


@pytest.mark.asyncio
async def test_the_bounds_keep_stored_messages_and_refuse_new_ones_outside_them(
    test_engine: AsyncEngine,
) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                _insert(connection, "Stored short")
                _insert(connection, "x" * 4000)
                module.upgrade()
            stored = connection.execute(
                text("SELECT count(*) FROM user_feedback WHERE message IN (:short, :long)"),
                {"short": "Stored short", "long": "x" * 4000},
            ).scalar_one()
            assert stored == 2
            for refused in ("New and short", "x" * 2001):
                with pytest.raises(IntegrityError), connection.begin_nested():
                    _insert(connection, refused)
            _insert(connection, "A new message of a fair length")
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
