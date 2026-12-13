"""Record the model profile of each cost row, and give each profile its own limits.

Revision ID: profile_limits
Revises: model_profile_choices
Create Date: 2026-12-11 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "profile_limits"
down_revision: str | None = "model_profile_choices"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LIMITS = ("max_job_cost_usd", "max_spend_month_usd", "max_spend_24h_usd", "warn_spend_24h_usd")


def upgrade() -> None:
    op.execute("ALTER TABLE cost_records ADD COLUMN model_profile_id text")
    op.execute("ALTER TABLE cost_records NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE cost_records SET model_profile_id = jobs.model_profile_id "
        "FROM jobs WHERE jobs.id = cost_records.job_id"
    )
    # A deleted job's spend counts toward the profile every job ran on before profiles.
    op.execute(
        "UPDATE cost_records SET model_profile_id = 'default' WHERE model_profile_id IS NULL"
    )
    op.execute("ALTER TABLE jobs FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE cost_records FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE cost_records ALTER COLUMN model_profile_id SET NOT NULL")
    op.execute(
        "COMMENT ON COLUMN cost_records.model_profile_id IS "
        "'Model profile the call ran on, kept when its job is deleted'"
    )
    for column in _LIMITS:
        op.execute(
            f"ALTER TABLE model_profile_choices ADD COLUMN {column} double precision "
            f"CONSTRAINT ck_model_profile_choices_{column} CHECK ({column} > 0)"
        )
    op.execute(
        "ALTER TABLE model_profile_choices ADD CONSTRAINT "
        "ck_model_profile_choices_warn_below_24h CHECK (warn_spend_24h_usd < max_spend_24h_usd)"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE model_profile_choices DROP CONSTRAINT ck_model_profile_choices_warn_below_24h"
    )
    for column in _LIMITS:
        op.execute(f"ALTER TABLE model_profile_choices DROP COLUMN {column}")
    op.execute("ALTER TABLE cost_records DROP COLUMN model_profile_id")
