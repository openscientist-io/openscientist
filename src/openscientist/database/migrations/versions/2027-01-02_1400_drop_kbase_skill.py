"""Drop the built-in KBase skill.

The skill reads a KBase token inside ``execute_code``, and no deployment gives
the executor one. Syncing a source never removes a skill whose file is gone, so
the row the built-in source ingested is deleted here.

Revision ID: drop_kbase_skill
Revises: dataset_kind
Create Date: 2027-01-02 14:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "drop_kbase_skill"
down_revision: str | None = "dataset_kind"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE skills NO FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        DELETE FROM skills USING skill_sources
        WHERE skills.source_id = skill_sources.id
            AND skill_sources.source_type = 'local'
            AND skills.source_path = 'domain/berkeley-data-lakehouse/kbase-query/SKILL.md'
        """
    )
    op.execute("ALTER TABLE skills FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """The skill's files are gone, so there is nothing to restore."""
