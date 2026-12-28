"""The migration adding ``jobs.model_profile_id`` puts existing jobs on the default profile."""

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
    / "2026-12-08_1300_jobs_model_profile_id.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("jobs_model_profile_id", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_existing_jobs_land_on_the_default_profile(test_engine: AsyncEngine) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                job_id = connection.execute(
                    text("INSERT INTO jobs (research_question) VALUES ('Older job') RETURNING id")
                ).scalar_one()
                module.upgrade()
            profile_id = connection.execute(
                text("SELECT model_profile_id FROM jobs WHERE id = :id"), {"id": job_id}
            ).scalar_one()
            assert profile_id == "default"
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
