"""The migration that adds plan jobs, ``research_plans`` and the OSAI switch
grants each role only its own part of a plan, and downgrades cleanly."""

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
    / "2026-12-10_1200_research_plans.py"
)
_JOB_COLUMNS = {"kind", "parent_job_id", "brief"}


def _migration(path: Path = _MIGRATION) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _job_columns(connection: Connection) -> set[str]:
    rows = connection.execute(
        text(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'jobs'"
        )
    )
    return {row[0] for row in rows} & _JOB_COLUMNS


def _policies(connection: Connection, table: str) -> set[str]:
    rows = connection.execute(
        text("SELECT policyname FROM pg_policies WHERE schemaname = 'public' AND tablename = :t"),
        {"t": table},
    )
    return {row[0] for row in rows}


def _has_osai_switch(connection: Connection) -> bool:
    return bool(
        connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns"
                " WHERE table_schema = 'public' AND table_name = 'admin_settings'"
                " AND column_name = 'osai_enabled')"
            )
        ).scalar()
    )


def _plans_table_exists(connection: Connection) -> bool:
    return bool(
        connection.execute(text("SELECT to_regclass('public.research_plans') IS NOT NULL")).scalar()
    )


def _table_privileges(connection: Connection, role: str) -> set[str]:
    return {
        privilege
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
        if connection.execute(
            text("SELECT has_table_privilege(:role, 'public.research_plans', :privilege)"),
            {"role": role, "privilege": privilege},
        ).scalar_one()
    }


def _updatable_columns(connection: Connection, role: str, table: str) -> set[str]:
    rows = connection.execute(
        text(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = :table"
            " AND has_column_privilege(:role, 'public.' || :table, column_name, 'UPDATE')"
        ),
        {"role": role, "table": table},
    )
    return {row[0] for row in rows}


@pytest.mark.asyncio
async def test_research_plans_upgrades_and_downgrades_cleanly(test_engine: AsyncEngine) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                assert _job_columns(connection) == set()
                assert not _plans_table_exists(connection)
                assert "jobs_insert_parent_owned" not in _policies(connection, "jobs")
                assert not _has_osai_switch(connection)
                module.upgrade()
            assert _job_columns(connection) == _JOB_COLUMNS
            assert _has_osai_switch(connection)
            assert "jobs_insert_parent_owned" in _policies(connection, "jobs")
            assert _policies(connection, "research_plans") == {
                "research_plans_all_owner",
                "research_plans_select_shared",
                "research_plans_agent_job",
                "research_plans_agent_only_own_job",
            }
            enabled, forced = connection.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
                    " WHERE oid = 'public.research_plans'::regclass"
                )
            ).one()
            assert enabled and forced
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.asyncio
async def test_each_role_writes_only_its_own_part_of_a_plan(test_engine: AsyncEngine) -> None:
    def run(connection: Connection) -> None:
        assert _table_privileges(connection, "openscientist_app") == {"SELECT", "INSERT"}
        assert _updatable_columns(connection, "openscientist_app", "research_plans") == {
            "edited",
            "updated_at",
        }
        assert _table_privileges(connection, "openscientist_agent") == {"SELECT"}
        assert _updatable_columns(connection, "openscientist_agent", "research_plans") == {
            "proposed",
            "updated_at",
        }
        # What a job is cannot change once the web has inserted it.
        for role in ("openscientist_app", "openscientist_agent"):
            assert not _updatable_columns(connection, role, "jobs") & _JOB_COLUMNS, role

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.asyncio
async def test_the_downgrade_ends_the_plan_jobs_still_under_way(test_engine: AsyncEngine) -> None:
    """Regression: a job that ended with no ``ended_at`` holds its slot time
    in the balancing scheduler for ever."""
    module = _migration()

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            owner = connection.execute(
                text(
                    "INSERT INTO users (email, name, is_approved)"
                    " VALUES (:email, 'Owner', true) RETURNING id"
                ),
                {"email": f"downgrade-{uuid4().hex}@osai.test"},
            ).scalar_one()
            plan, discovery = (
                connection.execute(
                    text(
                        "INSERT INTO jobs (owner_id, research_question, kind, status, started_at)"
                        " VALUES (:owner, 'A goal', :kind, 'running', now()) RETURNING id"
                    ),
                    {"owner": owner, "kind": kind},
                ).scalar_one()
                for kind in ("plan", "discovery")
            )
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
            ended = {
                row.id: (row.status, row.ended)
                for row in connection.execute(
                    text(
                        "SELECT id, status, ended_at IS NOT NULL AS ended FROM jobs"
                        " WHERE id IN (:plan, :discovery)"
                    ),
                    {"plan": plan, "discovery": discovery},
                )
            }
            assert ended == {plan: ("cancelled", True), discovery: ("running", False)}
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)


@pytest.mark.asyncio
async def test_the_downgrade_makes_the_runs_of_plans_private(test_engine: AsyncEngine) -> None:
    """The earlier release serves a public job's ``inputs/``, which holds other
    jobs' reports and hand-off files, to every signed-in reader."""
    module = _migration()

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            owner = connection.execute(
                text(
                    "INSERT INTO users (email, name, is_approved)"
                    " VALUES (:email, 'Owner', true) RETURNING id"
                ),
                {"email": f"downgrade-{uuid4().hex}@osai.test"},
            ).scalar_one()

            def job(**values: object) -> object:
                columns = ", ".join(["owner_id", "research_question", *values])
                params = ", ".join([":owner", "'A goal'", *(f":{name}" for name in values)])
                return connection.execute(
                    text(f"INSERT INTO jobs ({columns}) VALUES ({params}) RETURNING id"),
                    {"owner": owner, **values},
                ).scalar_one()

            plan = job(kind="plan", status="completed", is_public=True)
            launched = job(parent_job_id=plan, status="completed", is_public=True)
            deleted_plan = job(kind="plan", status="completed")
            orphaned = job(
                parent_job_id=deleted_plan,
                brief='{"run_key":"analysis"}',
                status="completed",
                is_public=True,
            )
            other = job(status="completed", is_public=True, brief="null")
            connection.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": deleted_plan})
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
            public = {
                row.id: row.is_public
                for row in connection.execute(
                    text("SELECT id, is_public FROM jobs WHERE owner_id = :owner"),
                    {"owner": owner},
                )
            }
            assert public == {plan: True, launched: False, orphaned: False, other: True}
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
