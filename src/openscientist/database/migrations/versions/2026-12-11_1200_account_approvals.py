"""Record account approvals and let an admin's own session approve accounts.

``approved_at`` and ``approved_by`` record when and by which admin an account
was approved, and ``approval_wait`` how long it waited for that admin.
Accounts approved before this revision keep all three NULL.
``approval_removed_at`` records that an admin removed the approval, which
automatic approval then respects. ``rejected_at`` and ``rejected_by`` record
that an admin rejected the account, which then cannot sign in until an admin
approves it. The admin settings row gains the email domains whose verified
sign-ins are approved automatically, empty by default.

A user session reads and updates every ``users`` row while its user is an
admin, and the app role may update the approval columns. A trigger narrows
that. A session acting for another account changes only the approval columns,
a session whose user is not an admin changes none of them, which the own-row
update policy would otherwise allow, and an admin never removes their own
approval or rejects their own account. An approval change waits for the
advisory lock that serialises admin rights changes before checking the actor
is an admin, and a rejection removes the account's admin rights, so of two
admins rejecting each other the second is refused. Sessions that act for no
user, the BYPASSRLS admin login and the sign-in flow, pass unchecked.

Revision ID: account_approvals
Revises: job_stop_request
Create Date: 2026-12-11 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "account_approvals"
down_revision: str | None = "job_stop_request"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTOR = "current_setting('app.current_user_id', TRUE)"
_APPROVAL_COLUMNS = (
    "is_approved",
    "approved_at",
    "approved_by",
    "approval_wait",
    "approval_removed_at",
    "rejected_at",
    "rejected_by",
)
_GRANTED = ", ".join(_APPROVAL_COLUMNS)
_OTHER_ROW_COLUMNS = ", ".join(f"'{column}'" for column in (*_APPROVAL_COLUMNS, "updated_at"))
_NEW_APPROVAL = ", ".join(f"NEW.{column}" for column in _APPROVAL_COLUMNS)
_OLD_APPROVAL = ", ".join(f"OLD.{column}" for column in _APPROVAL_COLUMNS)


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "approved_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the account was approved, NULL while pending or if unrecorded",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "approved_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            comment="Admin who approved the account, NULL for an automatic approval",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "approval_wait",
            sa.Interval(),
            nullable=True,
            comment="How long the account waited for the admin who approved it, NULL for an "
            "automatic approval or one lifting a rejection",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "approval_removed_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When an admin last removed the approval, cleared by the next approval",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "rejected_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When an admin rejected the account, which then cannot sign in",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "rejected_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            comment="Admin who rejected the account",
        ),
    )
    op.add_column(
        "admin_settings",
        sa.Column(
            "auto_approve_email_domains",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )

    op.execute(
        "CREATE POLICY users_select_admin ON users FOR SELECT TO openscientist_app "
        "USING (current_user_is_admin())"
    )
    op.execute(
        "CREATE POLICY users_update_admin ON users FOR UPDATE TO openscientist_app "
        "USING (current_user_is_admin()) WITH CHECK (current_user_is_admin())"
    )
    op.execute(f"GRANT UPDATE ({_GRANTED}) ON users TO openscientist_app")
    op.execute(
        f"""
        CREATE FUNCTION users_approval_actor_check() RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, pg_temp
        AS $$
        DECLARE
            actor text := NULLIF({_ACTOR}, '');
        BEGIN
            IF actor IS NULL THEN
                RETURN NEW;
            END IF;
            IF OLD.id::text <> actor
                AND to_jsonb(NEW) - ARRAY[{_OTHER_ROW_COLUMNS}]
                    IS DISTINCT FROM to_jsonb(OLD) - ARRAY[{_OTHER_ROW_COLUMNS}] THEN
                RAISE EXCEPTION 'only the approval of another account can change'
                    USING ERRCODE = 'OSA05';
            END IF;
            IF ROW({_NEW_APPROVAL}) IS NOT DISTINCT FROM ROW({_OLD_APPROVAL}) THEN
                RETURN NEW;
            END IF;
            PERFORM pg_advisory_xact_lock(hashtext('administrators'));
            IF NOT public.current_user_is_admin() THEN
                RAISE EXCEPTION 'only admins can change account approval'
                    USING ERRCODE = 'OSA03';
            END IF;
            IF OLD.id::text = actor AND (
                (OLD.is_approved AND NOT NEW.is_approved)
                OR (OLD.rejected_at IS NULL AND NEW.rejected_at IS NOT NULL)
            ) THEN
                RAISE EXCEPTION 'admins cannot remove their own approval'
                    USING ERRCODE = 'OSA04';
            END IF;
            IF OLD.rejected_at IS NULL AND NEW.rejected_at IS NOT NULL THEN
                DELETE FROM public.administrators WHERE user_id = OLD.id;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER users_approval_actor_check BEFORE UPDATE "
        "ON users FOR EACH ROW EXECUTE FUNCTION users_approval_actor_check()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER users_approval_actor_check ON users")
    op.execute("DROP FUNCTION users_approval_actor_check()")
    op.execute(f"REVOKE UPDATE ({_GRANTED}) ON users FROM openscientist_app")
    op.execute("DROP POLICY users_update_admin ON users")
    op.execute("DROP POLICY users_select_admin ON users")
    op.drop_column("admin_settings", "auto_approve_email_domains")
    op.drop_column("users", "rejected_by")
    op.drop_column("users", "rejected_at")
    op.drop_column("users", "approved_by")
    op.drop_column("users", "approval_removed_at")
    op.drop_column("users", "approval_wait")
    op.drop_column("users", "approved_at")
