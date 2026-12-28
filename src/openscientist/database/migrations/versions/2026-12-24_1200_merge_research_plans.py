"""Join the research plan and feedback message bounds migrations.

Revision ID: merge_research_plans
Revises: research_plans, feedback_message_bounds
Create Date: 2026-12-24 12:00:00
"""

from collections.abc import Sequence

revision: str = "merge_research_plans"
down_revision: tuple[str, str] = ("research_plans", "feedback_message_bounds")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
