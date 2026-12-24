"""Bound new feedback messages to 20 to 2000 characters.

The constraint is NOT VALID, so messages stored before this revision stay.

Revision ID: feedback_message_bounds
Revises: account_approvals
Create Date: 2026-12-15 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "feedback_message_bounds"
down_revision: str | None = "account_approvals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _bound(minimum: int, maximum: int, *, valid: bool) -> None:
    op.execute("ALTER TABLE user_feedback DROP CONSTRAINT ck_user_feedback_message_length")
    op.execute(
        "ALTER TABLE user_feedback ADD CONSTRAINT ck_user_feedback_message_length"
        f" CHECK (char_length(message) BETWEEN {minimum} AND {maximum})"
        + ("" if valid else " NOT VALID")
    )


def upgrade() -> None:
    _bound(20, 2000, valid=False)


def downgrade() -> None:
    _bound(1, 5000, valid=True)
