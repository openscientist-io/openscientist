"""Add plan jobs, the runs launched from them, research_plans and the OSAI switch.

A plan job (``jobs.kind = 'plan'``) runs the OSAI planner, whose plan lands in
``research_plans``. A run launched from a plan is an ordinary job that names
the plan in ``parent_job_id`` and carries its role in ``brief``. The three
columns define a job, so the web inserts them and nothing updates them.

A user's session may only hang a job under a job it owns. The plan's catalog
is written by the web, its proposal by the plan job's container and its edits
by the owner, so each role updates only its own column. A share reads the
plan. Making the job public does not open it.

With ``admin_settings.osai_enabled`` false, which it is until an administrator
switches it on, the New page hides OSAI and no plan job starts. Existing plans
stay readable and their runs launchable.

Revision ID: research_plans
Revises: table_search_indexes
Create Date: 2026-12-10 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "research_plans"
down_revision: str | None = "table_search_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OWNER = """
    current_setting('app.current_user_id', TRUE) IS NOT NULL
    AND EXISTS (
        SELECT 1 FROM jobs
        WHERE jobs.id = research_plans.job_id
        AND jobs.owner_id::text = current_setting('app.current_user_id', TRUE)
    )
"""
_SHARED = """
    current_setting('app.current_user_id', TRUE) IS NOT NULL
    AND EXISTS (
        SELECT 1 FROM jobs
        JOIN job_shares ON job_shares.job_id = jobs.id
        WHERE jobs.id = research_plans.job_id
        AND job_shares.shared_with_user_id::text = current_setting('app.current_user_id', TRUE)
    )
"""
_OWN_JOB = "job_id = agent_job_id()"

# A plan is written by a model and its job's container can rewrite the
# proposal at any time, so each JSON value has a size it cannot pass.
_PLAN_BYTES = 256 * 1024
_CATALOG_BYTES = 1024 * 1024


def upgrade() -> None:
    op.add_column(
        "admin_settings",
        sa.Column("osai_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "jobs",
        sa.Column(
            "kind",
            sa.String(20),
            nullable=False,
            server_default="discovery",
            comment="What the job runs: a discovery, or the OSAI planner (plan)",
        ),
    )
    op.create_check_constraint("ck_jobs_kind", "jobs", "kind IN ('discovery', 'plan')")
    op.add_column(
        "jobs",
        sa.Column(
            "parent_job_id",
            sa.UUID(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="jobs_parent_job_id_fkey"),
            nullable=True,
            comment="Plan job this job was launched from",
        ),
    )
    op.create_index("ix_jobs_parent_job_id", "jobs", ["parent_job_id"])
    op.add_column(
        "jobs",
        sa.Column(
            "brief",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="What the job was launched with beyond its question: its role in a plan",
        ),
    )
    op.create_check_constraint(
        "ck_jobs_brief_size", "jobs", f"brief IS NULL OR octet_length(brief::text) <= {_PLAN_BYTES}"
    )
    op.execute(
        """
        CREATE POLICY jobs_insert_parent_owned ON jobs
            AS RESTRICTIVE FOR INSERT TO openscientist_app
            WITH CHECK (
                parent_job_id IS NULL
                OR check_job_owner(parent_job_id, current_setting('app.current_user_id', TRUE))
            )
        """
    )

    op.execute(
        f"""
        CREATE TABLE research_plans (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            job_id uuid NOT NULL UNIQUE REFERENCES jobs (id) ON DELETE CASCADE,
            catalog jsonb NOT NULL,
            proposed jsonb,
            edited jsonb,
            CONSTRAINT ck_research_plans_catalog_size
                CHECK (octet_length(catalog::text) <= {_CATALOG_BYTES}),
            CONSTRAINT ck_research_plans_proposed_size
                CHECK (proposed IS NULL OR octet_length(proposed::text) <= {_PLAN_BYTES}),
            CONSTRAINT ck_research_plans_edited_size
                CHECK (edited IS NULL OR octet_length(edited::text) <= {_PLAN_BYTES})
        )
        """
    )
    op.execute(
        "COMMENT ON TABLE research_plans IS "
        "'The research plan of a plan job: what OSAI proposed and what the owner made of it'"
    )
    op.execute("COMMENT ON COLUMN research_plans.job_id IS 'Plan job the plan belongs to'")
    op.execute(
        "COMMENT ON COLUMN research_plans.catalog IS "
        "'Agents, skills, tools and MCP servers OSAI could choose from, as the web recorded them'"
    )
    op.execute("COMMENT ON COLUMN research_plans.proposed IS 'The plan OSAI submitted'")
    op.execute(
        "COMMENT ON COLUMN research_plans.edited IS "
        "'The owner''s version of the plan, NULL until first saved'"
    )
    op.execute("ALTER TABLE research_plans ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE research_plans FORCE ROW LEVEL SECURITY")

    # The default privileges hand every new table to the app role.
    op.execute("REVOKE ALL ON research_plans FROM openscientist_app")
    op.execute("GRANT SELECT, INSERT ON research_plans TO openscientist_app")
    op.execute("GRANT UPDATE (edited, updated_at) ON research_plans TO openscientist_app")
    op.execute(
        f"CREATE POLICY research_plans_all_owner ON research_plans "
        f"FOR ALL TO openscientist_app USING ({_OWNER})"
    )
    op.execute(
        f"CREATE POLICY research_plans_select_shared ON research_plans "
        f"FOR SELECT TO openscientist_app USING ({_SHARED})"
    )

    op.execute("REVOKE ALL ON research_plans FROM openscientist_agent")
    op.execute("GRANT SELECT ON research_plans TO openscientist_agent")
    op.execute("GRANT UPDATE (proposed, updated_at) ON research_plans TO openscientist_agent")
    for name, mode in (("agent_job", "PERMISSIVE"), ("agent_only_own_job", "RESTRICTIVE")):
        op.execute(
            f"CREATE POLICY research_plans_{name} ON research_plans AS {mode} "
            f"FOR ALL TO openscientist_agent USING ({_OWN_JOB}) WITH CHECK ({_OWN_JOB})"
        )


def downgrade() -> None:
    # Without ``kind`` a plan job reads as a discovery, so one that has not
    # ended would be started as one. It ends here.
    op.execute("ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        UPDATE jobs
        SET status = 'cancelled',
            cancellation_reason = 'Research plans were removed from this deployment',
            ended_at = now()
        WHERE kind = 'plan' AND status NOT IN ('completed', 'failed', 'cancelled')
        """
    )
    # A run's ``inputs/`` holds other jobs' reports and hand-off files, which
    # the earlier release serves to every reader of a public job. Deleting the
    # parent clears its foreign key but leaves the run key in the child's brief.
    op.execute(
        "UPDATE jobs SET is_public = false "
        "WHERE is_public AND (parent_job_id IS NOT NULL OR brief ? 'run_key')"
    )
    op.execute("ALTER TABLE jobs FORCE ROW LEVEL SECURITY")
    op.execute("DROP TABLE research_plans")
    op.execute("DROP POLICY jobs_insert_parent_owned ON jobs")
    op.drop_constraint("ck_jobs_brief_size", "jobs", type_="check")
    op.drop_column("jobs", "brief")
    op.drop_index("ix_jobs_parent_job_id", table_name="jobs")
    op.drop_column("jobs", "parent_job_id")
    op.drop_constraint("ck_jobs_kind", "jobs", type_="check")
    op.drop_column("jobs", "kind")
    op.drop_column("admin_settings", "osai_enabled")
