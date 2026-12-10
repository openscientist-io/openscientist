"""Research plan model: what OSAI proposed for a plan job and the owner's edits."""

from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base, UUIDv7Mixin


class ResearchPlan(UUIDv7Mixin, Base):
    """The research plan of a plan job.

    The web writes ``catalog`` when it creates the job, the job's container
    writes ``proposed``, and the owner writes ``edited``.
    """

    __tablename__ = "research_plans"

    __table_args__ = (
        CheckConstraint(
            "octet_length(catalog::text) <= 1048576", name="ck_research_plans_catalog_size"
        ),
        CheckConstraint(
            "proposed IS NULL OR octet_length(proposed::text) <= 262144",
            name="ck_research_plans_proposed_size",
        ),
        CheckConstraint(
            "edited IS NULL OR octet_length(edited::text) <= 262144",
            name="ck_research_plans_edited_size",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        comment="Plan job the plan belongs to",
    )

    catalog: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="Agents, skills, tools and MCP servers OSAI could choose from, as the web recorded them",
    )

    proposed: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="The plan OSAI submitted",
    )

    edited: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="The owner's version of the plan, NULL until first saved",
    )

    def __repr__(self) -> str:
        return f"<ResearchPlan(id={self.id}, job_id={self.job_id})>"
