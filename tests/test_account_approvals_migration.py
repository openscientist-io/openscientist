"""The account approvals migration upgrades and downgrades cleanly."""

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
    / "2026-12-11_1200_account_approvals.py"
)


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("account_approvals", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state(connection: Connection) -> tuple[set[str], set[str], bool, bool]:
    """The users policies, the approval columns, whether the trigger exists,
    and whether the app role may update ``is_approved``."""
    policies = set(
        connection.execute(
            text(
                "SELECT policyname FROM pg_policies"
                " WHERE schemaname = 'public' AND tablename = 'users'"
            )
        ).scalars()
    )
    columns = set(
        connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = 'public' AND column_name IN"
                " ('approved_at', 'approved_by', 'approval_wait', 'approval_removed_at',"
                " 'rejected_at', 'rejected_by', 'auto_approve_email_domains')"
            )
        ).scalars()
    )
    trigger = connection.execute(
        text(
            "SELECT count(*) FROM pg_trigger"
            " WHERE tgrelid = 'public.users'::regclass"
            " AND tgname = 'users_approval_actor_check'"
        )
    ).scalar_one()
    update = connection.execute(
        text(
            "SELECT has_column_privilege("
            "'openscientist_app', 'public.users', 'is_approved', 'UPDATE')"
        )
    ).scalar_one()
    return policies, columns, bool(trigger), bool(update)


@pytest.mark.asyncio
async def test_account_approvals_upgrades_and_downgrades_cleanly(
    test_engine: AsyncEngine,
) -> None:
    module = _migration()
    before = {"users_select_own", "users_update_own"}

    def run(connection: Connection) -> None:
        # DDL is transactional in Postgres, so rolling back keeps the shared schema.
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                module.downgrade()
                assert _state(connection) == (before, set(), False, False)
                module.upgrade()
            assert _state(connection) == (
                before | {"users_select_admin", "users_update_admin"},
                {
                    "approved_at",
                    "approved_by",
                    "approval_wait",
                    "approval_removed_at",
                    "rejected_at",
                    "rejected_by",
                    "auto_approve_email_domains",
                },
                True,
                True,
            )
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
