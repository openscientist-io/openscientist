"""Add the dataset versions each job was created with.

The admin login writes them when the job is created. A user session reads the
rows of the jobs it sees.

Revision ID: job_datasets
Revises: datasets
Create Date: 2026-12-22 13:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "job_datasets"
down_revision: str | None = "datasets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE job_datasets (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            job_id uuid NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
            dataset_version_id uuid NOT NULL REFERENCES dataset_versions (id) ON DELETE CASCADE,
            CONSTRAINT uq_job_datasets_version UNIQUE (job_id, dataset_version_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_job_datasets_dataset_version_id ON job_datasets (dataset_version_id)"
    )
    op.execute("COMMENT ON TABLE job_datasets IS 'Dataset versions a job was created with'")
    op.execute("COMMENT ON COLUMN job_datasets.job_id IS 'Job using the version'")
    op.execute("COMMENT ON COLUMN job_datasets.dataset_version_id IS 'Version the job uses'")

    op.execute("ALTER TABLE job_datasets ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE job_datasets FORCE ROW LEVEL SECURITY")
    # The default privileges hand every new table to the app role, which only reads this one.
    op.execute("REVOKE ALL ON job_datasets FROM openscientist_app")
    op.execute("GRANT SELECT ON job_datasets TO openscientist_app")
    op.execute(
        """
        CREATE POLICY job_datasets_select_visible ON job_datasets FOR SELECT
            TO openscientist_app
            USING (EXISTS (SELECT 1 FROM jobs WHERE jobs.id = job_datasets.job_id))
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE job_datasets")
