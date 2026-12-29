"""Add the admins' requests to download catalog entries.

Each row records one download the launcher runs, who asked, and whether it
failed or ended registered as a dataset version. At most one request per entry
runs at a time. Writes go through the admin login, and a user session reads
every row while its user is an admin.

Revision ID: dataset_downloads
Revises: job_prior_jobs
Create Date: 2026-12-28 13:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "dataset_downloads"
down_revision: str | None = "job_prior_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE dataset_downloads (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            catalog_key text NOT NULL
                CONSTRAINT ck_dataset_downloads_catalog_key
                CHECK (catalog_key ~ '^[A-Za-z0-9_][A-Za-z0-9._-]{0,254}$'),
            slug text NOT NULL,
            requested_by uuid REFERENCES users (id) ON DELETE SET NULL,
            state text NOT NULL DEFAULT 'running'
                CONSTRAINT ck_dataset_downloads_state
                CHECK (state IN ('running', 'failed', 'registered')),
            error text,
            finished_at timestamptz,
            watch_until timestamptz NOT NULL,
            dataset_version_id uuid REFERENCES dataset_versions (id) ON DELETE SET NULL,
            CONSTRAINT ck_dataset_downloads_finished
                CHECK ((state = 'running') = (finished_at IS NULL))
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_dataset_downloads_running "
        "ON dataset_downloads (catalog_key) WHERE state = 'running'"
    )
    comments = {
        "dataset_downloads": "Admins' requests to download catalog entries",
        "dataset_downloads.created_at": "When the download was requested",
        "dataset_downloads.catalog_key": "Catalog entry key, the version directory it fills",
        "dataset_downloads.slug": "Path name the entry registers under",
        "dataset_downloads.requested_by": "Admin who asked for the download",
        "dataset_downloads.state": "running, failed or registered",
        "dataset_downloads.error": "Why it failed",
        "dataset_downloads.finished_at": "When it failed or was registered",
        "dataset_downloads.watch_until": "When the web stops waiting for the launcher",
        "dataset_downloads.dataset_version_id": "Dataset version the download was registered as",
    }
    for target, comment in comments.items():
        kind = "COLUMN" if "." in target else "TABLE"
        quoted = comment.replace("'", "''")
        op.execute(f"COMMENT ON {kind} {target} IS '{quoted}'")

    op.execute("ALTER TABLE dataset_downloads ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE dataset_downloads FORCE ROW LEVEL SECURITY")
    # The default privileges hand every new table to the app role, which only reads this one.
    op.execute("REVOKE ALL ON dataset_downloads FROM openscientist_app")
    op.execute("GRANT SELECT ON dataset_downloads TO openscientist_app")
    op.execute(
        """
        CREATE POLICY dataset_downloads_select_admin ON dataset_downloads FOR SELECT
            TO openscientist_app
            USING (current_user_is_admin())
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE dataset_downloads")
