"""The migration that adds ``datasets.kind`` fills it for catalog entries
already registered, lets user sessions read it, and downgrades cleanly."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

_MIGRATION = (
    Path(__file__).parent.parent
    / "src/openscientist/database/migrations/versions"
    / "2027-01-02_1300_dataset_kind.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dataset_kind", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _has_column(connection: Connection) -> bool:
    return bool(
        connection.execute(
            text(
                "SELECT EXISTS (SELECT FROM information_schema.columns"
                " WHERE table_name = 'datasets' AND column_name = 'kind')"
            )
        ).scalar_one()
    )


def _dataset_with_version(connection: Connection, source_key: str) -> object:
    dataset = connection.execute(
        text(
            "INSERT INTO datasets (slug, name, description)"
            " VALUES (:slug, 'Kind test', 'Rows of a kind test.') RETURNING id"
        ),
        {"slug": f"kind-{uuid4().hex[:12]}"},
    ).scalar_one()
    connection.execute(
        text(
            "INSERT INTO dataset_versions (dataset_id, number, source_key, size_bytes, file_count)"
            " VALUES (:dataset, 1, :key, 1, 1)"
        ),
        {"dataset": dataset, "key": source_key},
    )
    return dataset


def _kind(connection: Connection, dataset: object) -> str | None:
    found: str | None = connection.execute(
        text("SELECT kind FROM datasets WHERE id = :id"), {"id": dataset}
    ).scalar_one()
    return found


@pytest.mark.asyncio
async def test_kind_is_filled_for_catalog_entries_and_downgrades_cleanly(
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
                genome = _dataset_with_version(connection, "hg38-ucsc-2014-01")
                upload = _dataset_with_version(connection, f"upload-{uuid4().hex[:12]}")
                module.upgrade()
            assert _has_column(connection)
            assert (_kind(connection, genome), _kind(connection, upload)) == ("genome", None)
            assert connection.execute(
                text(
                    "SELECT has_column_privilege("
                    "'openscientist_app', 'public.datasets', 'kind', 'SELECT')"
                )
            ).scalar_one()
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
