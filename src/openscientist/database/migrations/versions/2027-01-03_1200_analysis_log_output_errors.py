"""Keep the error and traceback of a failed action beside its output.

Revision ID: analysis_log_output_errors
Revises: dataset_kind
Create Date: 2027-01-03 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "analysis_log_output_errors"
down_revision: str | None = "dataset_kind"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("analysis_log_outputs", sa.Column("error", sa.Text(), nullable=True))
    op.add_column("analysis_log_outputs", sa.Column("traceback", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("analysis_log_outputs", "traceback")
    op.drop_column("analysis_log_outputs", "error")
