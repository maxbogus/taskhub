"""SQLAlchemy 2.0 models for TaskHub."""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from taskhub.prices import PriceSpec

JsonType = JSON().with_variant(JSONB(), "postgresql")


def _uuid() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    """Declarative base for all TaskHub tables."""


class WorkItemType(enum.StrEnum):
    epic = "epic"
    feature = "feature"
    task = "task"
    subtask = "subtask"
    #: A requirement (BR/FR/NFR/UC) is a graph node, not executable work:
    #: it owns edges and carries acceptance criteria, but never appears in
    #: queues, metrics or claims.
    requirement = "requirement"


class WorkStatus(enum.StrEnum):
    backlog = "backlog"
    ready = "ready"
    in_progress = "in_progress"
    blocked = "blocked"
    review = "review"
    done = "done"
    cancelled = "cancelled"
    archived = "archived"


class DependencyType(enum.StrEnum):
    blocks = "blocks"
    blocked_by = "blocked_by"
    relates = "relates"
    duplicates = "duplicates"


#: Provenance of a ``Dependency`` edge. The importer owns the edges it created
#: (``itsf-import``) and may reconcile them; anything else is a human decision
#: and must survive a re-import. ``NULL`` means the row predates the column, so
#: its origin cannot be proven — such a row is left alone as well.
DEPENDENCY_SOURCE_IMPORT = "itsf-import"
DEPENDENCY_SOURCE_MANUAL = "manual"


class NoteKind(enum.StrEnum):
    attempt = "attempt"
    blocker = "blocker"
    insight = "insight"
    comment = "comment"
    decision = "decision"
    handoff = "handoff"
    ledger = "ledger"


class DocType(enum.StrEnum):
    spec = "spec"
    adr = "adr"
    runbook = "runbook"
    readme = "readme"
    design = "design"


class SessionSource(enum.StrEnum):
    cline = "cline"
    claude_code = "claude_code"
    cursor = "cursor"
    manual = "manual"
    imported = "imported"


class AgentRole(enum.StrEnum):
    agent = "agent"
    human = "human"
    reviewer = "reviewer"


def _enum(enum_cls: type[enum.Enum]) -> Enum:
    """Portable enum column: stored as text, works on SQLite and PostgreSQL."""

    return Enum(
        enum_cls,
        native_enum=False,
        values_callable=lambda e: [member.value for member in e],
    )


class Project(Base):
    __tablename__ = "project"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    root_path: Mapped[str] = mapped_column(String(1024))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    config: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    instances: Mapped[list[Instance]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    work_items: Mapped[list[WorkItem]] = relationship(back_populates="project")
    documents: Mapped[list[Document]] = relationship(back_populates="project")
    templates: Mapped[list[TaskTemplate]] = relationship(back_populates="project")
    sessions: Mapped[list[Session]] = relationship(back_populates="project")


class Instance(Base):
    __tablename__ = "instance"
    __table_args__ = (
        UniqueConstraint("project_id", "hostname", "container_id", name="uq_instance"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    hostname: Mapped[str] = mapped_column(String(255))
    container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    environment: Mapped[str] = mapped_column(String(32), default="local")
    config: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    project: Mapped[Project] = relationship(back_populates="instances")


class WorkItem(Base):
    __tablename__ = "work_item"
    __table_args__ = (
        UniqueConstraint("project_id", "external_ref", name="uq_work_item_external_ref"),
        Index("ix_work_item_status_priority_order", "status", "priority", "order_index"),
        Index("ix_work_item_project_status", "project_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    instance_id: Mapped[str | None] = mapped_column(ForeignKey("instance.id"), nullable=True)
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("work_item.id"), nullable=True, index=True
    )
    type: Mapped[WorkItemType] = mapped_column(_enum(WorkItemType), default=WorkItemType.task)
    title: Mapped[str] = mapped_column(String(512))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[WorkStatus] = mapped_column(
        _enum(WorkStatus), default=WorkStatus.backlog, index=True
    )
    priority: Mapped[int] = mapped_column(Integer, default=3, index=True)
    order_index: Mapped[float] = mapped_column(Float, default=1000.0)
    estimate_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    required_skill: Mapped[str | None] = mapped_column(String(120), nullable=True)
    acceptance_criteria: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    project: Mapped[Project] = relationship(back_populates="work_items")
    parent: Mapped[WorkItem | None] = relationship(
        remote_side="WorkItem.id", back_populates="children"
    )
    children: Mapped[list[WorkItem]] = relationship(
        back_populates="parent", cascade="save-update, merge"
    )
    notes: Mapped[list[Note]] = relationship(
        back_populates="work_item", cascade="all, delete-orphan"
    )
    sessions: Mapped[list[Session]] = relationship(back_populates="work_item")
    outgoing: Mapped[list[Dependency]] = relationship(
        foreign_keys="Dependency.from_id",
        back_populates="from_item",
        cascade="all, delete-orphan",
    )
    incoming: Mapped[list[Dependency]] = relationship(
        foreign_keys="Dependency.to_id",
        back_populates="to_item",
        cascade="all, delete-orphan",
    )


class Dependency(Base):
    """Directed dependency.

    ``from_id`` is the blocker, ``to_id`` is the blocked item. For
    ``blocked_by`` the meaning reads "to_id is blocked by from_id"; for
    ``blocks`` it reads "from_id blocks to_id". Both are normalised the same
    way so a single query can resolve blockers.
    """

    __tablename__ = "dependency"
    __table_args__ = (
        UniqueConstraint("from_id", "to_id", "type", name="uq_dependency"),
        Index("ix_dependency_to_type", "to_id", "type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    from_id: Mapped[str] = mapped_column(ForeignKey("work_item.id", ondelete="CASCADE"), index=True)
    to_id: Mapped[str] = mapped_column(ForeignKey("work_item.id", ondelete="CASCADE"), index=True)
    type: Mapped[DependencyType] = mapped_column(
        _enum(DependencyType), default=DependencyType.blocked_by
    )
    #: Who created the edge: ``itsf-import``, ``manual``, or ``NULL`` when the
    #: row predates the column (origin unknown, never reconciled automatically).
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)

    from_item: Mapped[WorkItem] = relationship(foreign_keys=[from_id], back_populates="outgoing")
    to_item: Mapped[WorkItem] = relationship(foreign_keys=[to_id], back_populates="incoming")


class Note(Base):
    __tablename__ = "note"
    __table_args__ = (
        Index("ix_note_project_created", "project_id", "created_at"),
        Index("ix_note_item_created", "work_item_id", "created_at"),
        Index("uq_note_external_ref", "project_id", "external_ref", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    work_item_id: Mapped[str | None] = mapped_column(
        ForeignKey("work_item.id", ondelete="CASCADE"), nullable=True, index=True
    )
    kind: Mapped[NoteKind] = mapped_column(_enum(NoteKind), default=NoteKind.comment)
    content: Mapped[str] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # Stable key of the imported source entry, e.g.
    # "docs/ledger/decisions.jsonl:ADR-001". NULL for interactive notes;
    # SQLite/PostgreSQL treat NULLs as distinct in the unique index.
    external_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    work_item: Mapped[WorkItem | None] = relationship(back_populates="notes")


class Document(Base):
    __tablename__ = "document"
    __table_args__ = (UniqueConstraint("project_id", "type", "slug", name="uq_document"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    type: Mapped[DocType] = mapped_column(_enum(DocType), default=DocType.spec)
    slug: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(512))
    content: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(32), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    project: Mapped[Project] = relationship(back_populates="documents")


class TaskTemplate(Base):
    __tablename__ = "task_template"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=True, index=True
    )
    type: Mapped[str] = mapped_column(String(32), default="task")
    name: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    project: Mapped[Project | None] = relationship(back_populates="templates")


class Agent(Base):
    __tablename__ = "agent"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(32), default="mcp-client")
    role: Mapped[AgentRole] = mapped_column(_enum(AgentRole), default=AgentRole.agent)
    meta: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class Claim(Base):
    __tablename__ = "claim"
    __table_args__ = (Index("ix_claim_active", "work_item_id", "expires_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    work_item_id: Mapped[str] = mapped_column(
        ForeignKey("work_item.id", ondelete="CASCADE"), index=True
    )
    agent_id: Mapped[str] = mapped_column(ForeignKey("agent.id"), index=True)
    acquired_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ModelPrice(Base):
    """Price of one model, valid over a time window (M11).

    Rates are stored as **micro-USD per 1M tokens** (integers): the
    project forbids floats in monetary arithmetic and SQLite cannot
    store ``Decimal`` natively. ``pattern`` is a glob matched against
    ``Metric.model``; the more specific pattern wins.
    """

    __tablename__ = "model_price"
    __table_args__ = (
        UniqueConstraint("pattern", "valid_from", name="uq_model_price_pattern_valid_from"),
        Index("ix_model_price_pattern", "pattern"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    pattern: Mapped[str] = mapped_column(String(255))
    provider: Mapped[str | None] = mapped_column(String(120), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    input_usd_micro: Mapped[int] = mapped_column(Integer, default=0)
    output_usd_micro: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_usd_micro: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_usd_micro: Mapped[int] = mapped_column(Integer, default=0)
    valid_from: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    def to_spec(self) -> PriceSpec:
        """Return this row as a price spec for the estimator."""
        return PriceSpec(
            pattern=self.pattern,
            provider=self.provider,
            currency=self.currency,
            input_usd_micro=self.input_usd_micro,
            output_usd_micro=self.output_usd_micro,
            cache_read_usd_micro=self.cache_read_usd_micro,
            cache_write_usd_micro=self.cache_write_usd_micro,
            valid_from=self.valid_from,
            valid_to=self.valid_to,
        )


class Subscription(Base):
    """A flat monthly AI subscription — not billed per token (M11).

    MiniMax, clinepass and similar plans cost a fixed amount per month
    regardless of tokens. Stored as **micro-USD per month** (integers), keyed
    by ``provider`` (one active plan per provider) and applied globally, so
    every project carries the same monthly baseline. ``archived_at``
    soft-archives a cancelled plan instead of deleting it.
    """

    __tablename__ = "subscription"
    __table_args__ = (UniqueConstraint("provider", name="uq_subscription_provider"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(120), index=True)
    usd_per_month_micro: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Session(Base):
    __tablename__ = "session"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey("project.id", ondelete="SET NULL"), nullable=True, index=True
    )
    work_item_id: Mapped[str | None] = mapped_column(
        ForeignKey("work_item.id", ondelete="SET NULL"), nullable=True, index=True
    )
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agent.id"), nullable=True)
    source: Mapped[SessionSource] = mapped_column(
        _enum(SessionSource), default=SessionSource.manual
    )
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    model: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)

    work_item: Mapped[WorkItem | None] = relationship(back_populates="sessions")
    project: Mapped[Project | None] = relationship(back_populates="sessions")
    metrics: Mapped[list[Metric]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )


class Metric(Base):
    __tablename__ = "metric"
    __table_args__ = (Index("ix_metric_recorded", "recorded_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("session.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    active_ms: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    raw: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    session: Mapped[Session] = relationship(back_populates="metrics")
