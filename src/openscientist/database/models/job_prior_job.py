"""The earlier jobs a job reads."""

from uuid import UUID

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base, UUIDv7Mixin


class JobPriorJob(UUIDv7Mixin, Base):
    """An earlier job a job was created to read."""

    __tablename__ = "job_prior_jobs"
    __table_args__ = (UniqueConstraint("job_id", "prior_job_id", name="uq_job_prior_jobs_prior"),)

    job_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        comment="Job reading the earlier job",
    )
    prior_job_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="Earlier job it reads",
    )
