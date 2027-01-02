"""Skill model for domain-specific analysis capabilities."""

from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import Base, UUIDv7Mixin

if TYPE_CHECKING:
    from .skill_source import SkillSource


class Skill(UUIDv7Mixin, Base):
    """Domain-specific skill for scientific analysis."""

    __tablename__ = "skills"

    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Human-readable skill name",
    )

    slug: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        index=True,
        comment="URL-friendly identifier (unique within category)",
    )

    category: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        index=True,
        comment="Skill category (e.g., metabolomics, genomics, data-science)",
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Brief description of what the skill does",
    )

    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="Full markdown content of the skill",
    )

    files: Mapped[dict[str, str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default="{}",
        comment="Text of the other files in the skill's directory, by path relative to it",
    )

    tags: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default="[]",
        comment="Array of tags for filtering and search",
    )

    search_vector: Mapped[str | None] = mapped_column(
        TSVECTOR,
        nullable=True,
        comment="Full-text search vector (auto-generated)",
    )

    source_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("skill_sources.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Skill source this skill was synced from (NULL for built-in)",
    )

    source_path: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Path within source where skill was found",
    )

    content_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="SHA256 hash of content and files for change detection",
    )

    commit_sha: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="Git commit SHA when skill was synced",
    )

    is_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
        index=True,
        comment="Whether this skill is available for use",
    )

    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="1",
        comment="Version number for tracking updates",
    )

    # Relationships
    source: Mapped["SkillSource | None"] = relationship(back_populates="skills")

    def __repr__(self) -> str:
        return (
            f"<Skill(id={self.id}, name={self.name}, category={self.category}, slug={self.slug})>"
        )
