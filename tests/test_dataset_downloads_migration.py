"""The catalog downloads migration downgrades cleanly and upgrades back to a
table the app role only reads, under forced RLS."""

from __future__ import annotations

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.test_datasets_migration import _migration


def _table(connection: Connection) -> tuple[bool, bool, list[str], list[str]] | None:
    """Whether RLS is on and forced for ``dataset_downloads``, with the app
    role's privileges and the table's policies."""
    row = connection.execute(
        text(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE relnamespace = 'public'::regnamespace AND relname = 'dataset_downloads'"
        )
    ).one_or_none()
    if row is None:
        return None
    privileges = connection.execute(
        text(
            "SELECT privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'dataset_downloads' AND grantee = 'openscientist_app'"
        )
    ).scalars()
    policies = connection.execute(
        text("SELECT policyname FROM pg_policies WHERE tablename = 'dataset_downloads'")
    ).scalars()
    return row.relrowsecurity, row.relforcerowsecurity, sorted(privileges), sorted(policies)


@pytest.mark.asyncio
async def test_dataset_downloads_downgrades_and_upgrades_cleanly(test_engine: AsyncEngine) -> None:
    migration = _migration("2026-12-28_1300_dataset_downloads.py")

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                assert _table(connection) is None
                migration.upgrade()
            assert _table(connection) == (
                True,
                True,
                ["SELECT"],
                ["dataset_downloads_select_admin"],
            )
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
