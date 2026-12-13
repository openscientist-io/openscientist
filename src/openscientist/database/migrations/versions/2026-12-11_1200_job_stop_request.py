"""Add the request that asks a running job to stop iterating and write its report.

The web writes it through the admin login, and the container reads it through
its table-wide SELECT on ``jobs``, so neither role needs a new grant.

Revision ID: job_stop_request
Revises: table_search_indexes
Create Date: 2026-12-11 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "job_stop_request"
down_revision: str | None = "table_search_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("stop_request", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "stop_request")
