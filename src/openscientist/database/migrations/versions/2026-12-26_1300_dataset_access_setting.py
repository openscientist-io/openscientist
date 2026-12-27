"""Add the rule deciding which datasets new jobs hold.

Revision ID: dataset_access_setting
Revises: picked_datasets
Create Date: 2026-12-26 13:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "dataset_access_setting"
down_revision: str | None = "picked_datasets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE admin_settings ADD COLUMN dataset_access text NOT NULL DEFAULT 'all_granted'
            CONSTRAINT ck_admin_settings_dataset_access
            CHECK (dataset_access IN ('all_granted', 'picked'))
        """
    )
    op.execute(
        "COMMENT ON COLUMN admin_settings.dataset_access IS "
        "'Which datasets new jobs hold, all_granted or picked'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE admin_settings DROP COLUMN dataset_access")
