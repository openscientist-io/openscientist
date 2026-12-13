"""Add the admin's choices per model profile and the admin's default profile.

Revision ID: model_profile_choices
Revises: jobs_model_profile_id
Create Date: 2026-12-08 14:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "model_profile_choices"
down_revision: str | None = "jobs_model_profile_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE model_profile_choices (
            profile_id text PRIMARY KEY,
            enabled boolean NOT NULL,
            model text,
            anthropic_chat_model text,
            anthropic_small_fast_model text,
            anthropic_default_sonnet_model text,
            anthropic_default_haiku_model text,
            anthropic_default_opus_model text,
            harness text NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by uuid REFERENCES users (id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        "COMMENT ON TABLE model_profile_choices IS "
        "'Whether new jobs may run on each model profile, and its models and harness'"
    )
    op.execute("ALTER TABLE admin_settings ADD COLUMN default_model_profile_id text")
    op.execute(
        "COMMENT ON COLUMN admin_settings.default_model_profile_id IS "
        "'Model profile new jobs run on'"
    )
    # Every request reads the choices through the app role, only the admin login writes them.
    op.execute(
        "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON model_profile_choices FROM openscientist_app"
    )
    op.execute("REVOKE ALL ON model_profile_choices FROM openscientist_agent")


def downgrade() -> None:
    op.execute("ALTER TABLE admin_settings DROP COLUMN default_model_profile_id")
    op.execute("DROP TABLE model_profile_choices")
