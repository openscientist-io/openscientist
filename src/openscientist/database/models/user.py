"""User model for authentication and authorization."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Optional
from uuid import UUID

from sqlalchemy import Boolean, ColumnElement, DateTime, ForeignKey, Interval, String, func
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import Base, UUIDv7Mixin

if TYPE_CHECKING:
    from .administrator import Administrator
    from .api_key import APIKey
    from .job import Job
    from .oauth_account import OAuthAccount
    from .session import Session


class User(UUIDv7Mixin, Base):
    """User account."""

    __tablename__ = "users"

    email: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        nullable=False,
        index=True,
        comment="User's primary email address",
    )

    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="User's display name",
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
        comment="Whether user account is active",
    )

    is_approved: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="Whether user is approved by an administrator to start jobs",
    )

    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the account was approved, NULL while pending or if unrecorded",
    )

    approved_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who approved the account, NULL for an automatic approval",
    )

    approval_wait: Mapped[timedelta | None] = mapped_column(
        Interval,
        nullable=True,
        comment="How long the account waited for the admin who approved it, NULL for an "
        "automatic approval or one lifting a rejection",
    )

    approval_removed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When an admin last removed the approval, cleared by the next approval",
    )

    rejected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When an admin rejected the account, which then cannot sign in",
    )

    rejected_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Admin who rejected the account",
    )

    is_priority: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="Whether this user's queued jobs start ahead of other users' jobs",
    )

    ntfy_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
        comment="Whether push notifications via ntfy.sh are enabled",
    )

    ntfy_topic: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        unique=True,
        comment="Unique ntfy.sh topic for this user's notifications",
    )

    # Relationships
    oauth_accounts: Mapped[list["OAuthAccount"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )

    sessions: Mapped[list["Session"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )

    api_keys: Mapped[list["APIKey"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )

    jobs: Mapped[list["Job"]] = relationship(
        back_populates="owner",
    )

    administrator: Mapped[Optional["Administrator"]] = relationship(
        back_populates="user",
        uselist=False,
        foreign_keys="[Administrator.user_id]",
    )

    @hybrid_property
    def waiting_since(self) -> datetime:
        """When the account began waiting for an admin, at sign-up or when an
        admin last removed its approval."""
        return self.approval_removed_at or self.created_at

    @waiting_since.inplace.expression
    @classmethod
    def _waiting_since_expression(cls) -> ColumnElement[datetime]:
        return func.coalesce(cls.approval_removed_at, cls.created_at)

    def mark_approved(self) -> None:
        """Approve the account now, automatically, lifting any rejection."""
        if self.is_approved:
            return
        self.is_approved = True
        self.approved_at = datetime.now(UTC)
        self.approved_by = None
        self.approval_removed_at = None
        self.rejected_at = None
        self.rejected_by = None

    def __repr__(self) -> str:
        return f"<User(id={self.id}, email={self.email}, name={self.name})>"
