"""Record the model profile each job runs on, existing jobs on the env's default profile."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "jobs_model_profile_id"
down_revision: str | None = "table_search_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column(
            "model_profile_id",
            sa.Text(),
            nullable=False,
            server_default="default",
            comment="Model profile the job runs on",
        ),
    )


def downgrade() -> None:
    op.drop_column("jobs", "model_profile_id")
