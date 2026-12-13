"""Store the model profiles an admin creates in the admin page.

Revision ID: admin_model_profiles
Revises: profile_limits
Create Date: 2026-12-13 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "admin_model_profiles"
down_revision: str | None = "profile_limits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE admin_model_profiles (
            id text PRIMARY KEY,
            label text NOT NULL,
            models text[] NOT NULL,
            values_ciphertext text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_by uuid REFERENCES users (id) ON DELETE SET NULL,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by uuid REFERENCES users (id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        "COMMENT ON TABLE admin_model_profiles IS "
        "'Model profiles created in the admin page, joined after the operator''s'"
    )
    op.execute(
        "COMMENT ON COLUMN admin_model_profiles.values_ciphertext IS "
        "'The profile''s provider variables as encrypted JSON'"
    )
    # Only the admin login reads the credentials, at startup and after each edit.
    op.execute("REVOKE ALL ON admin_model_profiles FROM openscientist_app")
    op.execute("REVOKE ALL ON admin_model_profiles FROM openscientist_agent")


def downgrade() -> None:
    op.execute("DROP TABLE admin_model_profiles")
