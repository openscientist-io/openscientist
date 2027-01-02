"""Add the other files of a skill's directory, such as its references and scripts.

Existing skills get theirs at the next sync. Every GitHub source forgets its
last commit, so that sync reads the archive again even when the commit is
unchanged.

Revision ID: skill_files
Revises: dataset_kind
Create Date: 2027-01-02 14:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "skill_files"
down_revision: str | None = "dataset_kind"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE skills ADD COLUMN files jsonb NOT NULL DEFAULT '{}'")
    op.execute(
        "COMMENT ON COLUMN skills.files IS "
        "'Text of the other files in the skill''s directory, by path relative to it'"
    )
    op.execute(
        "COMMENT ON COLUMN skills.content_hash IS "
        "'SHA256 hash of content and files for change detection'"
    )
    op.execute("UPDATE skill_sources SET last_commit_sha = NULL")


def downgrade() -> None:
    op.execute(
        "COMMENT ON COLUMN skills.content_hash IS 'SHA256 hash of content for change detection'"
    )
    op.execute("ALTER TABLE skills DROP COLUMN files")
