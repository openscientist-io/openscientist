"""Add the iteration in which a hypothesis was tested.

The container's UPDATE on ``hypotheses`` is granted column by column, so it
gets this column too.

Revision ID: hypothesis_tested_iteration
Revises: dataset_downloads
Create Date: 2027-01-02 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "hypothesis_tested_iteration"
down_revision: str | None = "dataset_downloads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "hypotheses",
        sa.Column(
            "tested_at_iteration",
            sa.Integer(),
            nullable=True,
            comment="Iteration in which the hypothesis was tested",
        ),
    )
    op.execute("GRANT UPDATE (tested_at_iteration) ON hypotheses TO openscientist_agent")


def downgrade() -> None:
    op.drop_column("hypotheses", "tested_at_iteration")
