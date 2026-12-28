"""Record each job's dataset access rule and hide picked jobs from recipients lacking their datasets.

Under the all granted rule a job holds every dataset its owner may use. Under
the picked rule it holds the datasets its owner picked, and only users granted
every one of them, admins and the owner see it.

Revision ID: picked_datasets
Revises: job_datasets
Create Date: 2026-12-26 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "picked_datasets"
down_revision: str | None = "job_datasets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTOR = "current_setting('app.current_user_id', TRUE)"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE jobs ADD COLUMN dataset_access text NOT NULL DEFAULT 'all_granted'
            CONSTRAINT ck_jobs_dataset_access CHECK (dataset_access IN ('all_granted', 'picked'))
        """
    )
    op.execute(
        "COMMENT ON COLUMN jobs.dataset_access IS "
        "'The dataset access rule the job was created under, all_granted or picked'"
    )

    # Reads job_datasets past RLS, whose own policy reads jobs and would recurse.
    op.execute(
        f"""
        CREATE FUNCTION job_dataset_grants_held(p_job_id uuid) RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT NOT EXISTS (
                SELECT 1
                FROM public.job_datasets jd
                JOIN public.dataset_versions dv ON dv.id = jd.dataset_version_id
                WHERE jd.job_id = p_job_id
                  AND NOT EXISTS (
                      SELECT 1 FROM public.dataset_grants g
                      WHERE g.dataset_id = dv.dataset_id
                        AND g.user_id::text = {_ACTOR}
                  )
            )
        $$
        """
    )
    # Restrictive, so every policy reading jobs, those of the job's rows included, hides the job.
    op.execute(
        f"""
        CREATE POLICY jobs_picked_datasets_held ON jobs AS RESTRICTIVE FOR ALL
            TO openscientist_app
            USING (
                dataset_access = 'all_granted'
                OR owner_id::text = {_ACTOR}
                OR current_user_is_admin()
                OR job_dataset_grants_held(id)
            )
        """
    )

    op.execute(
        """
        CREATE FUNCTION jobs_guard_datasets() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
        BEGIN
            IF NEW.dataset_access IS DISTINCT FROM OLD.dataset_access THEN
                RAISE EXCEPTION 'a job keeps the dataset_access it was created with'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.is_public AND NOT OLD.is_public AND NEW.dataset_access = 'picked'
               AND EXISTS (SELECT 1 FROM public.job_datasets WHERE job_id = NEW.id)
            THEN
                RAISE EXCEPTION 'a job holding picked datasets cannot be public'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    # No column list, which would tie the trigger to is_public and block that column's own downgrade.
    op.execute(
        """
        CREATE TRIGGER jobs_guard_datasets BEFORE UPDATE ON jobs
            FOR EACH ROW EXECUTE FUNCTION jobs_guard_datasets()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER jobs_guard_datasets ON jobs")
    op.execute("DROP FUNCTION jobs_guard_datasets()")
    op.execute("DROP POLICY jobs_picked_datasets_held ON jobs")
    op.execute("DROP FUNCTION job_dataset_grants_held(uuid)")
    op.execute("ALTER TABLE jobs DROP COLUMN dataset_access")
