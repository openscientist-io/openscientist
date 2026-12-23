"""Add datasets, their versions and the users granted each.

Admins register datasets from directories of the launcher's dataset source,
each version one directory, and grant them to single users. A deleted dataset
keeps its rows, its versions release their directories and its path name is
free again. Writes go through the admin login.

A user session reads the live datasets it is granted, and every live one while
its user is an admin, their versions, and its own grants, or every grant while
its user is an admin. It never sees the source directory a version names.

Revision ID: datasets
Revises: feedback_message_bounds
Create Date: 2026-12-22 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "datasets"
down_revision: str | None = "feedback_message_bounds"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTOR = "current_setting('app.current_user_id', TRUE)"
_TABLES = ("datasets", "dataset_versions", "dataset_grants")
_READABLE = {
    "datasets": "id, created_at, updated_at, slug, name, description, agent_notes, deleted_at",
    "dataset_versions": "id, created_at, dataset_id, number, size_bytes, file_count, entries",
    "dataset_grants": "id, created_at, dataset_id, user_id",
}


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE datasets (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            slug text NOT NULL
                CONSTRAINT ck_datasets_slug
                CHECK (slug ~ '^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$'),
            name text NOT NULL
                CONSTRAINT ck_datasets_name CHECK (char_length(btrim(name)) BETWEEN 1 AND 200),
            description text NOT NULL
                CONSTRAINT ck_datasets_description
                CHECK (char_length(btrim(description)) BETWEEN 1 AND 1024),
            agent_notes text NOT NULL DEFAULT ''
                CONSTRAINT ck_datasets_agent_notes CHECK (char_length(agent_notes) <= 20000),
            created_by uuid REFERENCES users (id) ON DELETE SET NULL,
            deleted_at timestamptz,
            deleted_by uuid REFERENCES users (id) ON DELETE SET NULL
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_datasets_live_slug ON datasets (slug) WHERE deleted_at IS NULL"
    )
    op.execute(
        r"""
        CREATE TABLE dataset_versions (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            dataset_id uuid NOT NULL REFERENCES datasets (id) ON DELETE CASCADE,
            number integer NOT NULL CONSTRAINT ck_dataset_versions_number CHECK (number >= 1),
            source_key text NOT NULL
                CONSTRAINT ck_dataset_versions_source_key
                CHECK (source_key ~ '^[A-Za-z0-9_][A-Za-z0-9._-]{0,254}$'),
            holds_source boolean NOT NULL DEFAULT true,
            size_bytes bigint NOT NULL CONSTRAINT ck_dataset_versions_size CHECK (size_bytes >= 0),
            file_count integer NOT NULL
                CONSTRAINT ck_dataset_versions_file_count CHECK (file_count >= 0),
            entries text[] NOT NULL DEFAULT '{}',
            registered_by uuid REFERENCES users (id) ON DELETE SET NULL,
            CONSTRAINT uq_dataset_versions_number UNIQUE (dataset_id, number)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_dataset_versions_held_source "
        "ON dataset_versions (source_key) WHERE holds_source"
    )
    op.execute(
        """
        CREATE TABLE dataset_grants (
            id uuid PRIMARY KEY DEFAULT uuidv7(),
            created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            dataset_id uuid NOT NULL REFERENCES datasets (id) ON DELETE CASCADE,
            user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            granted_by uuid REFERENCES users (id) ON DELETE SET NULL,
            CONSTRAINT uq_dataset_grants_user UNIQUE (dataset_id, user_id)
        )
        """
    )
    op.execute("CREATE INDEX ix_dataset_grants_user_id ON dataset_grants (user_id)")

    comments = {
        "datasets": "Datasets admins register from the launcher's dataset source",
        "datasets.slug": "Path name under /datasets, unique among live datasets",
        "datasets.name": "Human-readable name",
        "datasets.description": "What the data is, shown to users and the agent",
        "datasets.agent_notes": "File formats, loading and caveats, read by the agent when needed",
        "datasets.created_by": "Admin who registered it",
        "datasets.deleted_at": "When an admin deleted it",
        "datasets.deleted_by": "Admin who deleted it",
        "dataset_versions": "Immutable versions of a dataset, each a directory of the source",
        "dataset_versions.dataset_id": "Dataset this version belongs to",
        "dataset_versions.number": "Version number within the dataset, from 1",
        "dataset_versions.source_key": "Directory name in the launcher's dataset source",
        "dataset_versions.holds_source": (
            "Whether the version still holds its directory, false once its dataset is deleted"
        ),
        "dataset_versions.size_bytes": "Bytes of regular files, measured at registration",
        "dataset_versions.file_count": "Regular files, counted at registration",
        "dataset_versions.entries": (
            "Top-level entries at registration, directories ending in a slash"
        ),
        "dataset_versions.registered_by": "Admin who registered the version",
        "dataset_grants": "Users granted a dataset, covering all its versions",
        "dataset_grants.dataset_id": "Dataset granted",
        "dataset_grants.user_id": "User granted access",
        "dataset_grants.granted_by": "Admin who granted it",
    }
    for target, comment in comments.items():
        kind = "COLUMN" if "." in target else "TABLE"
        quoted = comment.replace("'", "''")
        op.execute(f"COMMENT ON {kind} {target} IS '{quoted}'")

    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        # The default privileges hand every new table to the app role, which only reads these.
        op.execute(f"REVOKE ALL ON {table} FROM openscientist_app")
        op.execute(f"GRANT SELECT ({_READABLE[table]}) ON {table} TO openscientist_app")

    op.execute(
        f"""
        CREATE POLICY dataset_grants_select_own_or_admin ON dataset_grants FOR SELECT
            TO openscientist_app
            USING (current_user_is_admin() OR ({_ACTOR} IS NOT NULL AND user_id::text = {_ACTOR}))
        """
    )
    op.execute(
        f"""
        CREATE POLICY datasets_select_granted ON datasets FOR SELECT TO openscientist_app
            USING (
                deleted_at IS NULL
                AND (
                    current_user_is_admin()
                    OR EXISTS (
                        SELECT 1 FROM dataset_grants
                        WHERE dataset_grants.dataset_id = datasets.id
                            AND dataset_grants.user_id::text = {_ACTOR}
                    )
                )
            )
        """
    )
    op.execute(
        """
        CREATE POLICY dataset_versions_select_visible ON dataset_versions FOR SELECT
            TO openscientist_app
            USING (
                EXISTS (SELECT 1 FROM datasets WHERE datasets.id = dataset_versions.dataset_id)
            )
        """
    )


def downgrade() -> None:
    # One statement, as the datasets policy reads dataset_grants, which references datasets.
    op.execute("DROP TABLE dataset_grants, dataset_versions, datasets")
