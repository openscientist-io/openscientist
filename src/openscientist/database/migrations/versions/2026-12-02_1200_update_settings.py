"""Offer beta releases, and bound how long an update waits on jobs awaiting feedback."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "update_settings"
down_revision: str | None = "table_search_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "admin_settings",
        sa.Column("include_prereleases", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "admin_settings",
        sa.Column(
            "update_feedback_wait_hours", sa.Float(), nullable=False, server_default=sa.text("24")
        ),
    )
    op.create_check_constraint(
        "ck_admin_settings_update_feedback_wait_hours",
        "admin_settings",
        "update_feedback_wait_hours > 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_admin_settings_update_feedback_wait_hours", "admin_settings")
    op.drop_column("admin_settings", "update_feedback_wait_hours")
    op.drop_column("admin_settings", "include_prereleases")
