"""Add the earlier jobs each job reads.

The admin login writes them when the job is created. A user session reads the
rows of the jobs it sees.

Revision ID: job_prior_jobs
Revises: dataset_access_setting
Create Date: 2026-12-28 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "job_prior_jobs"
down_revision: str | None = "dataset_access_setting"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE job_prior_jobs (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            job_id uuid NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
            prior_job_id uuid NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
            CONSTRAINT uq_job_prior_jobs_prior UNIQUE (job_id, prior_job_id)
        )
        """
    )
    op.execute("CREATE INDEX ix_job_prior_jobs_prior_job_id ON job_prior_jobs (prior_job_id)")
    op.execute("COMMENT ON TABLE job_prior_jobs IS 'Earlier jobs a job reads'")
    op.execute("COMMENT ON COLUMN job_prior_jobs.job_id IS 'Job reading the earlier job'")
    op.execute("COMMENT ON COLUMN job_prior_jobs.prior_job_id IS 'Earlier job it reads'")

    op.execute("ALTER TABLE job_prior_jobs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE job_prior_jobs FORCE ROW LEVEL SECURITY")
    # The default privileges hand every new table to the app role, which only reads this one.
    op.execute("REVOKE ALL ON job_prior_jobs FROM openscientist_app")
    op.execute("GRANT SELECT ON job_prior_jobs TO openscientist_app")
    op.execute(
        """
        CREATE POLICY job_prior_jobs_select_visible ON job_prior_jobs FOR SELECT
            TO openscientist_app
            USING (EXISTS (SELECT 1 FROM jobs WHERE jobs.id = job_prior_jobs.job_id))
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE job_prior_jobs")
