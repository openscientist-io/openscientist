"""The datasets migrations downgrade cleanly and upgrade back to forced RLS and the picked rule."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

from openscientist.database.models import (
    Dataset,
    DatasetDownload,
    DatasetGrant,
    DatasetVersion,
    JobDataset,
)

DATASET_TABLES = (
    Dataset.__tablename__,
    DatasetVersion.__tablename__,
    DatasetGrant.__tablename__,
    JobDataset.__tablename__,
    DatasetDownload.__tablename__,
)
_VERSIONS = Path(__file__).parent.parent / "src/openscientist/database/migrations/versions"


def _migration(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _VERSIONS / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _forced(connection: Connection) -> set[str]:
    return set(
        connection.execute(
            text(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
                " AND relrowsecurity AND relforcerowsecurity AND relname = ANY(:tables)"
            ),
            {"tables": list(DATASET_TABLES)},
        ).scalars()
    )


def _existing(connection: Connection) -> set[str]:
    return set(
        connection.execute(
            text("SELECT tablename FROM pg_tables WHERE tablename = ANY(:tables)"),
            {"tables": list(DATASET_TABLES)},
        ).scalars()
    )


def _picked_rule(connection: Connection) -> bool:
    """Whether jobs carries the dataset rule and the policy hiding picked jobs."""
    return bool(
        connection.execute(
            text(
                "SELECT EXISTS (SELECT FROM information_schema.columns"
                " WHERE table_name = 'jobs' AND column_name = 'dataset_access')"
                " AND EXISTS (SELECT FROM pg_policies"
                " WHERE tablename = 'jobs' AND policyname = 'jobs_picked_datasets_held')"
            )
        ).scalar_one()
    )


@pytest.mark.asyncio
async def test_datasets_downgrade_and_upgrade_cleanly(test_engine: AsyncEngine) -> None:
    datasets = _migration("2026-12-22_1200_datasets.py")
    job_datasets = _migration("2026-12-22_1300_job_datasets.py")
    picked = _migration("2026-12-26_1200_picked_datasets.py")
    downloads = _migration("2026-12-28_1300_dataset_downloads.py")

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                downloads.downgrade()
                picked.downgrade()
                assert not _picked_rule(connection)
                job_datasets.downgrade()
                datasets.downgrade()
                assert _existing(connection) == set()
                datasets.upgrade()
                job_datasets.upgrade()
                picked.upgrade()
                downloads.upgrade()
            assert _forced(connection) == set(DATASET_TABLES)
            assert _picked_rule(connection)
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
