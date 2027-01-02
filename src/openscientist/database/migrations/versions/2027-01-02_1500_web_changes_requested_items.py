"""Let the web change what a job's research question asks for.

The owner and edit shares correct it on the job page, and the jobs RLS
policies already limit the UPDATE to them.

Revision ID: web_changes_requested_items
Revises: job_requested_items
Create Date: 2027-01-02 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "web_changes_requested_items"
down_revision: str | None = "job_requested_items"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT UPDATE (requested_items) ON jobs TO openscientist_app")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (requested_items) ON jobs FROM openscientist_app")
