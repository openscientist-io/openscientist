"""Add what a job's research question asks for.

The container records it through its column-level UPDATE on ``jobs``, so it
gets this column too.

Revision ID: job_requested_items
Revises: dataset_kind
Create Date: 2027-01-02 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "job_requested_items"
down_revision: str | None = "dataset_kind"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column(
            "requested_items",
            JSONB(),
            nullable=True,
            comment="What the research question asks for, in order, each a deliverable or a test",
        ),
    )
    op.execute("GRANT UPDATE (requested_items) ON jobs TO openscientist_agent")


def downgrade() -> None:
    op.drop_column("jobs", "requested_items")
