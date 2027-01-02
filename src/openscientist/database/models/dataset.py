"""Datasets admins register from the launcher's dataset source, and who may use them."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base, UUIDv7Mixin

#: A dataset's path name, which jobs see as ``/datasets/<slug>``.
SLUG_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"
NAME_MAX_LENGTH = 200
DESCRIPTION_MAX_LENGTH = 1024
AGENT_NOTES_MAX_LENGTH = 20000


class Dataset(UUIDv7Mixin, Base):
    """A dataset, whose files are its versions' directories in the source.

    A deleted dataset keeps its row, so past jobs still name it, and frees its
    path name. User sessions read the datasets they are granted, and admins
    every live one. Writes go through the admin login.
    """

    __tablename__ = "datasets"

    slug: Mapped[str] = mapped_column(Text, nullable=False, comment="Path name under /datasets")
    name: Mapped[str] = mapped_column(Text, nullable=False, comment="Human-readable name")
    description: Mapped[str] = mapped_column(
        Text, nullable=False, comment="What the data is, shown to users and the agent"
    )
    agent_notes: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="",
        comment="File formats, loading and caveats, which the agent reads when needed",
    )
    kind: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Catalog kind (files, files-tree, genome, ontology), null when registered by hand",
    )
    created_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who registered it",
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="When an admin deleted it"
    )
    deleted_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who deleted it",
    )


class DatasetVersion(UUIDv7Mixin, Base):
    """One immutable version of a dataset, a top-level directory of the source."""

    __tablename__ = "dataset_versions"
    __table_args__ = (UniqueConstraint("dataset_id", "number", name="uq_dataset_versions_number"),)

    dataset_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("datasets.id", ondelete="CASCADE"),
        nullable=False,
        comment="Dataset this version belongs to",
    )
    number: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="Version number within the dataset, from 1"
    )
    source_key: Mapped[str] = mapped_column(
        Text, nullable=False, comment="Directory name in the launcher's dataset source"
    )
    holds_source: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
        comment="Whether the version still holds its directory, false once its dataset is deleted",
    )
    size_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="Bytes of regular files, measured at registration"
    )
    file_count: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="Regular files, counted at registration"
    )
    entries: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default="{}",
        comment="Top-level entries at registration, directories ending in a slash",
    )
    registered_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who registered the version",
    )


class JobDataset(UUIDv7Mixin, Base):
    """A dataset version a job was created with."""

    __tablename__ = "job_datasets"
    __table_args__ = (
        UniqueConstraint("job_id", "dataset_version_id", name="uq_job_datasets_version"),
    )

    job_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        comment="Job using the version",
    )
    dataset_version_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("dataset_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="Version the job uses",
    )


class DatasetGrant(UUIDv7Mixin, Base):
    """One user's access to one dataset, covering all its versions."""

    __tablename__ = "dataset_grants"
    __table_args__ = (UniqueConstraint("dataset_id", "user_id", name="uq_dataset_grants_user"),)

    dataset_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("datasets.id", ondelete="CASCADE"),
        nullable=False,
        comment="Dataset granted",
    )
    user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="User granted access",
    )
    granted_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who granted it",
    )


class DatasetDownload(UUIDv7Mixin, Base):
    """An admin's request for the launcher to download a catalog entry, whose
    ``created_at`` is when it was requested.

    Admin sessions read every row and writes go through the admin login.
    """

    __tablename__ = "dataset_downloads"

    catalog_key: Mapped[str] = mapped_column(
        Text, nullable=False, comment="Catalog entry key, the version directory it fills"
    )
    slug: Mapped[str] = mapped_column(
        Text, nullable=False, comment="Path name the entry registers under"
    )
    requested_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who asked for the download",
    )
    state: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'running'"),
        comment="running, failed or registered",
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True, comment="Why it failed")
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="When it failed or was registered"
    )
    watch_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="When the web stops waiting for the launcher",
    )
    dataset_version_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("dataset_versions.id", ondelete="SET NULL"),
        nullable=True,
        comment="Dataset version the download was registered as",
    )
