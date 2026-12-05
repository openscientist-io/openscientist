"""Index jobs.ended_at, which bounds the admin usage window."""

from collections.abc import Sequence

from alembic import op

revision: str = "jobs_ended_at_index"
down_revision: str | None = "job_cost_visibility"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_jobs_ended_at", "jobs", ["ended_at"])


def downgrade() -> None:
    op.drop_index("ix_jobs_ended_at", table_name="jobs")
