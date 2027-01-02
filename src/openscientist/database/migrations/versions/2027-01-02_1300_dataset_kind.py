"""Add the catalog kind of a dataset, which picks its icon.

Datasets already holding a catalog entry's directory get the kind that entry
has in this release's catalog. Datasets registered by hand keep a null kind.
User sessions read it like the other columns they may read.

Revision ID: dataset_kind
Revises: hypothesis_tested_iteration
Create Date: 2027-01-02 13:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "dataset_kind"
down_revision: str | None = "hypothesis_tested_iteration"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATALOG_KINDS = {
    "hg38-ucsc-2014-01": "genome",
    "mm39-ucsc-2020-09": "genome",
    "gencode-human-v50": "files",
    "gencode-mouse-vm39": "files",
    "clinvar-grch38-2026-12-15": "files",
    "mondo-2026-12-01": "ontology",
    "hpo-2026-12-09": "ontology",
    "go-2026-08-05": "ontology",
    "uberon-2026-11-05": "ontology",
    "cl-2026-12-22": "ontology",
    "chebi-rel257": "ontology",
    "open-targets-26.12": "files-tree",
    "gwas-gcst90704646": "files",
    "pathway-identifiers-2026": "files",
    "string-intact-2026": "files",
    "alliance-models-9.0.0": "files",
    "mp-2026-12-17": "ontology",
    "ado-2023-09-20": "ontology",
}


def upgrade() -> None:
    op.execute(
        "ALTER TABLE datasets ADD COLUMN kind text"
        " CONSTRAINT ck_datasets_kind"
        " CHECK (kind IN ('files', 'files-tree', 'genome', 'ontology'))"
    )
    op.execute(
        "COMMENT ON COLUMN datasets.kind IS "
        "'Catalog kind (files, files-tree, genome, ontology), null when registered by hand'"
    )
    values = ", ".join(f"('{key}', '{kind}')" for key, kind in _CATALOG_KINDS.items())
    op.execute(
        f"""
        UPDATE datasets SET kind = catalog.kind
        FROM dataset_versions, (VALUES {values}) AS catalog (source_key, kind)
        WHERE dataset_versions.dataset_id = datasets.id
            AND dataset_versions.source_key = catalog.source_key
        """
    )
    op.execute("GRANT SELECT (kind) ON datasets TO openscientist_app")


def downgrade() -> None:
    op.execute("ALTER TABLE datasets DROP COLUMN kind")
