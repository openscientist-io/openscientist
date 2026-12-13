"""The migration adding ``cost_records.model_profile_id`` puts existing spend on its job's profile."""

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
    / "2026-12-11_1000_profile_limits.py"
)

_COST = """
    INSERT INTO cost_records (
        job_id, operation_type, provider, model, input_tokens, output_tokens, cost_usd
    ) VALUES (:job_id, 'discovery', 'anthropic', 'claude-sonnet-4-6', 1, 1, 1.0)
    RETURNING id
"""


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("profile_limits", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_existing_spend_lands_on_its_jobs_profile_or_the_default(
    test_engine: AsyncEngine,
) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                job_id = connection.execute(
                    text(
                        "INSERT INTO jobs (research_question, model_profile_id) "
                        "VALUES ('Older job', 'bedrock-prod') RETURNING id"
                    )
                ).scalar_one()
                of_job = connection.execute(text(_COST), {"job_id": job_id}).scalar_one()
                of_deleted_job = connection.execute(text(_COST), {"job_id": None}).scalar_one()
                module.upgrade()
            rows = connection.execute(
                text("SELECT id, model_profile_id FROM cost_records WHERE id IN (:a, :b)"),
                {"a": of_job, "b": of_deleted_job},
            ).all()
            profiles = {row.id: row.model_profile_id for row in rows}
            assert profiles == {of_job: "bedrock-prod", of_deleted_job: "default"}
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
