"""The migration that drops the built-in KBase skill removes it from the
built-in source and leaves every other skill."""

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
    / "2027-01-02_1400_drop_kbase_skill.py"
)
_KBASE_PATH = "domain/berkeley-data-lakehouse/kbase-query/SKILL.md"


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("drop_kbase_skill", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source(connection: Connection, source_type: str) -> object:
    return connection.execute(
        text(
            "INSERT INTO skill_sources (source_type, name, path, url)"
            " VALUES (:type, :name, '/app/skills', 'https://example.org/skills') RETURNING id"
        ),
        {"type": source_type, "name": f"Source {uuid4().hex[:12]}"},
    ).scalar_one()


def _skill(connection: Connection, source: object, slug: str, path: str) -> object:
    return connection.execute(
        text(
            "INSERT INTO skills (name, slug, category, content, content_hash, source_id, source_path)"
            " VALUES (:slug, :slug, :category, 'Body', 'hash', :source, :path) RETURNING id"
        ),
        {"slug": slug, "category": f"c-{uuid4().hex[:12]}", "source": source, "path": path},
    ).scalar_one()


def _remaining(connection: Connection, skills: list[object]) -> set[object]:
    return set(
        connection.execute(
            text("SELECT id FROM skills WHERE id = ANY(:ids)"), {"ids": skills}
        ).scalars()
    )


@pytest.mark.asyncio
async def test_only_the_built_in_kbase_skill_is_dropped(test_engine: AsyncEngine) -> None:
    module = _migration()

    def run(connection: Connection) -> None:
        transaction = connection.begin()
        try:
            local = _source(connection, "local")
            github = _source(connection, "github")
            kbase = _skill(connection, local, "kbase-query", _KBASE_PATH)
            genomics = _skill(connection, local, "genomics", "domain/genomics/SKILL.md")
            foreign = _skill(connection, github, "kbase-query", _KBASE_PATH)
            with Operations.context(MigrationContext.configure(connection)):
                module.upgrade()
            assert _remaining(connection, [kbase, genomics, foreign]) == {genomics, foreign}
        finally:
            transaction.rollback()

    async with test_engine.connect() as conn:
        await conn.run_sync(run)
