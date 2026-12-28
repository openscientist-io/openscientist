"""Job model for scientific analysis jobs."""

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import Base, UUIDv7Mixin

if TYPE_CHECKING:
    from .cost_record import CostRecord
    from .hypothesis import Hypothesis
    from .job_chat_message import JobChatMessage
    from .job_data_file import JobDataFile
    from .job_share import JobShare
    from .user import User


class Job(UUIDv7Mixin, Base):
    """Scientific analysis job."""

    __tablename__ = "jobs"

    __table_args__ = (
        CheckConstraint("kind IN ('discovery', 'plan')", name="ck_jobs_kind"),
        CheckConstraint(
            "brief IS NULL OR octet_length(brief::text) <= 262144", name="ck_jobs_brief_size"
        ),
    )

    owner_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="User who owns this job (NULL for orphaned legacy jobs)",
    )

    research_question: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="Research question that drives the agent prompt",
    )

    short_title: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="Optional short display label (model- or user-generated)",
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="User-provided job description",
    )

    kind: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default="discovery",
        comment="What the job runs: a discovery, or the OSAI planner (plan)",
    )

    parent_job_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Plan job this job was launched from",
    )

    brief: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="What the job was launched with beyond its question: its role in a plan",
    )

    use_hypotheses: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="Whether hypothesis tracking tools are enabled",
    )

    investigation_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default="autonomous",
        comment="Investigation mode (autonomous or coinvestigate)",
    )

    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        index=True,
        server_default="pending",
        comment="Current job status (pending/running/completed/failed/cancelled)",
    )

    max_iterations: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="5",
        comment="Maximum number of analysis iterations allowed",
    )

    current_iteration: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
        comment="Current iteration number (0-based)",
    )

    pdb_code: Mapped[str | None] = mapped_column(
        String(10),
        nullable=True,
        comment="PDB code if analyzing existing structure",
    )

    space_group: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
        comment="Crystal space group",
    )

    llm_provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        server_default="vertex",
        comment="LLM provider being used (vertex/bedrock/cborg)",
    )

    llm_config: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="LLM configuration (model, temperature, etc.)",
    )

    data_summary: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="Structured data summary used for prompting and UI",
    )

    version_info: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="Runtime provenance (claude_code_version, claude_agent_sdk_version, etc.)",
    )

    agent_status: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Current agent status message for live UI updates",
    )

    agent_status_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Timestamp when agent_status was last updated",
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the job last took a slot, for the balancing scheduler",
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
        comment="When the job last ended, for the balancing scheduler",
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Error message if job failed",
    )

    failed_phase: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        comment="The phase a failed job failed in (iterations/report), so a report failure can be regenerated",
    )

    cancellation_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Reason why the job was cancelled",
    )

    queue_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Why a queued job waits on a budget limit; cleared when it starts or is cancelled",
    )

    stop_note: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Why a completed job stopped early, at a budget limit or on request, or that its budget could not be checked",
    )

    stop_request: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Why a running job was asked to stop iterating and write its report from the findings so far",
    )

    is_public: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="The owner has made this job readable by any signed-in user",
    )

    result_summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Final analysis summary",
    )

    consensus_answer: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Consensus answer to the research question if one was reached",
    )

    # Relationships
    owner: Mapped["User | None"] = relationship(back_populates="jobs")

    shares: Mapped[list["JobShare"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )

    data_files: Mapped[list["JobDataFile"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )

    hypotheses: Mapped[list["Hypothesis"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )

    chat_messages: Mapped[list["JobChatMessage"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )

    cost_records: Mapped[list["CostRecord"]] = relationship(
        back_populates="job",
        passive_deletes="all",
    )

    def __repr__(self) -> str:
        snippet = self.research_question[:50] if self.research_question else ""
        return (
            f"<Job(id={self.id}, research_question={snippet!r}, status={self.status}, "
            f"owner_id={self.owner_id})>"
        )
