"""Trigram indexes for the table searches over cost records, feedback and API keys."""

from collections.abc import Sequence

from alembic import op

revision: str = "table_search_indexes"
down_revision: str | None = "jobs_ended_at_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX ix_cost_records_search_trgm ON cost_records USING gin (
            (job_id::text) gin_trgm_ops, model gin_trgm_ops, provider gin_trgm_ops
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_user_feedback_message_trgm ON user_feedback "
        "USING gin (message gin_trgm_ops)"
    )
    op.execute("CREATE INDEX ix_api_keys_name_trgm ON api_keys USING gin (name gin_trgm_ops)")


def downgrade() -> None:
    op.drop_index("ix_api_keys_name_trgm", table_name="api_keys")
    op.drop_index("ix_user_feedback_message_trgm", table_name="user_feedback")
    op.drop_index("ix_cost_records_search_trgm", table_name="cost_records")
