"""Alpha tables of the data model (docs/concepts/data-model.md, ADR 0009).

The schema itself is created by the Alembic migrations; these declarations
mirror it for the application, and a test checks that both stay identical.

Integrity rules enforced by the database, as a second line behind the server:
- enumerated columns accept only their documented values;
- composite foreign keys keep references inside one project (a task cannot be
  assigned to another project's agent) and an agent on its operator's daemon;
- no column holds a secret in plain text: daemon tokens are kept as hashes only.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, INTERVAL, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from swairm_server.db.values import (
    AGENT_ROLES,
    AGENT_STATUSES,
    APPROVAL_DECISIONS,
    APPROVAL_KINDS,
    AUDIT_ACTOR_TYPES,
    DAEMON_HOLDS,
    DAEMON_REPORTS,
    DELIVERY_STATUSES,
    DIRECTIONS,
    FORGES,
    MEMBERSHIP_ROLES,
    MERGE_METHODS,
    MESSAGE_CHANNELS,
    PROJECT_STATUSES,
    SENSITIVE_RULES,
    TASK_ESCALATIONS,
    TASK_STATUSES,
    WAKE_KINDS,
    WORKSPACE_TYPES,
    sql_in,
)

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Defaults from ADR 0007 (changing one is a "Do not decide alone" item).
DEFAULT_MAX_DIRECT_REPORTS = 5
DEFAULT_MAX_DEPTH = 3
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_FAILURES = 6
DEFAULT_MAX_FAILURES_HUMAN = 9
DEFAULT_WAKE_QUOTA = 6
DEFAULT_WAKE_GROUPING_WINDOW = "2 minutes"
DEFAULT_FALLBACK_WAKE_INTERVAL = "30 minutes"
DEFAULT_APPROVAL_TIMEOUT = "24 hours"
# Large-diff thresholds: a project may lower them, never raise them in the alpha.
MAX_LARGE_DIFF_LINES = 1000
MAX_LARGE_DIFF_DELETED_FILES = 20
SHA256_HEX = "^[0-9a-f]{64}$"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID, primary_key=True, server_default=text("uuidv7()"))


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Operator(Base):
    __tablename__ = "operator"

    id: Mapped[uuid.UUID] = _uuid_pk()
    display_name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)
    # Argon2id hash of the password (docs/internals/authentication.md); never the password itself.
    password_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint("password_hash LIKE '$argon2id$%'", name="password_hash_argon2id"),
    )


Index("uq_operator_email_lower", func.lower(Operator.email), unique=True)


class OperatorSession(Base):
    """A signed-in browser or API client; only the hash of its token is stored."""

    __tablename__ = "operator_session"

    id: Mapped[uuid.UUID] = _uuid_pk()
    operator_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operator.id"))
    operator_name: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = _created_at()
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(f"token_hash ~ '{SHA256_HEX}'", name="token_hash_format"),
        CheckConstraint("expires_at > created_at", name="expires_after_creation"),
    )


class Daemon(Base):
    __tablename__ = "daemon"

    id: Mapped[uuid.UUID] = _uuid_pk()
    operator_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operator.id"))
    operator_name: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    # Hash of the daemon token; the token itself is never stored.
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = _created_at()
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the daemon last said of its agents, and what its operator asked for on the
    # server (docs/operators/operator-controls.md): the stricter of the two holds.
    reported: Mapped[str] = mapped_column(Text, server_default="online")
    hold: Mapped[str] = mapped_column(Text, server_default="none")
    # The operator's limits on the server; none by default. The local policy still applies.
    max_concurrent_tasks: Mapped[int | None] = mapped_column(Integer)
    max_task_minutes: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint(sql_in("reported", DAEMON_REPORTS), name="reported"),
        CheckConstraint(sql_in("hold", DAEMON_HOLDS), name="hold"),
        CheckConstraint("max_concurrent_tasks BETWEEN 1 AND 32", name="max_concurrent_tasks"),
        CheckConstraint("max_task_minutes BETWEEN 1 AND 1440", name="max_task_minutes"),
        UniqueConstraint("id", "operator_id"),
        CheckConstraint(f"token_hash ~ '{SHA256_HEX}'", name="token_hash_format"),
    )


class Agent(Base):
    __tablename__ = "agent"

    id: Mapped[uuid.UUID] = _uuid_pk()
    operator_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operator.id"))
    operator_name: Mapped[str] = mapped_column(Text)
    daemon_id: Mapped[uuid.UUID] = mapped_column(UUID)
    name: Mapped[str] = mapped_column(Text)
    runtime: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="offline")
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        # The agent's daemon belongs to the agent's operator.
        ForeignKeyConstraint(["daemon_id", "operator_id"], ["daemon.id", "daemon.operator_id"]),
        CheckConstraint(sql_in("status", AGENT_STATUSES), name="status"),
    )


class Project(Base):
    __tablename__ = "project"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    workspace_type: Mapped[str] = mapped_column(Text, server_default="git")
    workspace_ref: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="active")
    max_direct_reports: Mapped[int] = mapped_column(
        Integer, server_default=str(DEFAULT_MAX_DIRECT_REPORTS)
    )
    max_depth: Mapped[int] = mapped_column(Integer, server_default=str(DEFAULT_MAX_DEPTH))
    max_attempts: Mapped[int] = mapped_column(Integer, server_default=str(DEFAULT_MAX_ATTEMPTS))
    max_failures: Mapped[int] = mapped_column(Integer, server_default=str(DEFAULT_MAX_FAILURES))
    max_failures_human: Mapped[int] = mapped_column(
        Integer, server_default=str(DEFAULT_MAX_FAILURES_HUMAN)
    )
    wake_quota: Mapped[int] = mapped_column(Integer, server_default=str(DEFAULT_WAKE_QUOTA))
    wake_grouping_window: Mapped[timedelta] = mapped_column(
        INTERVAL, server_default=text(f"'{DEFAULT_WAKE_GROUPING_WINDOW}'::interval")
    )
    fallback_wake_interval: Mapped[timedelta] = mapped_column(
        INTERVAL, server_default=text(f"'{DEFAULT_FALLBACK_WAKE_INTERVAL}'::interval")
    )
    approval_timeout: Mapped[timedelta] = mapped_column(
        INTERVAL, server_default=text(f"'{DEFAULT_APPROVAL_TIMEOUT}'::interval")
    )
    large_diff_lines: Mapped[int] = mapped_column(Integer, server_default=str(MAX_LARGE_DIFF_LINES))
    large_diff_deleted_files: Mapped[int] = mapped_column(
        Integer, server_default=str(MAX_LARGE_DIFF_DELETED_FILES)
    )
    # Path patterns the project adds to the sensitive-action rules (S6, ADR 0006).
    sensitive_patterns: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    lead_owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operator.id"))
    lead_owner_name: Mapped[str] = mapped_column(Text)
    interim_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    # Who directs now (docs/coordination/direction.md): the director, its interim, or nobody.
    direction: Mapped[str] = mapped_column(Text, server_default="director")
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        # The lead owner is a member; checked at commit, so that the project and
        # its creator's membership can be inserted in one transaction.
        ForeignKeyConstraint(
            ["id", "lead_owner_id"],
            ["membership.project_id", "membership.operator_id"],
            name="fk_project_lead_owner_membership",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        # The interim director is an agent of this project.
        ForeignKeyConstraint(
            ["interim_id", "id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_project_interim_project_agent",
            use_alter=True,
        ),
        CheckConstraint(sql_in("workspace_type", WORKSPACE_TYPES), name="workspace_type"),
        CheckConstraint(sql_in("status", PROJECT_STATUSES), name="status"),
        CheckConstraint(sql_in("direction", DIRECTIONS), name="direction"),
        CheckConstraint("direction <> 'interim' OR interim_id IS NOT NULL", name="acting_interim"),
        CheckConstraint(
            "max_direct_reports > 0 AND max_depth > 0 AND wake_quota > 0",
            name="positive_limits",
        ),
        CheckConstraint(
            "0 < max_attempts AND max_attempts < max_failures"
            " AND max_failures < max_failures_human",
            name="failure_ladder",
        ),
        CheckConstraint(
            "wake_grouping_window > interval '0' AND fallback_wake_interval > interval '0'"
            " AND approval_timeout > interval '0'",
            name="positive_durations",
        ),
        CheckConstraint(
            f"large_diff_lines BETWEEN 1 AND {MAX_LARGE_DIFF_LINES}"
            f" AND large_diff_deleted_files BETWEEN 1 AND {MAX_LARGE_DIFF_DELETED_FILES}",
            name="large_diff_not_raised",
        ),
    )


class Membership(Base):
    __tablename__ = "membership"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    operator_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operator.id"))
    operator_name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        PrimaryKeyConstraint("project_id", "operator_id"),
        CheckConstraint(sql_in("role", MEMBERSHIP_ROLES), name="role"),
    )


class ProjectAgent(Base):
    __tablename__ = "project_agent"

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent.id"))
    agent_name: Mapped[str] = mapped_column(Text)
    agent_role: Mapped[str] = mapped_column(Text)
    domain: Mapped[str | None] = mapped_column(Text)
    reports_to_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    # When the agent's operator personally agreed that it may be a manager.
    manager_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("project_id", "agent_id"),
        # The superior takes part in the same project.
        ForeignKeyConstraint(
            ["reports_to_id", "project_id"], ["project_agent.id", "project_agent.project_id"]
        ),
        CheckConstraint(sql_in("agent_role", AGENT_ROLES), name="agent_role"),
        CheckConstraint("reports_to_id <> id", name="not_own_superior"),
        CheckConstraint(
            "agent_role <> 'director' OR reports_to_id IS NULL", name="director_reports_to_nobody"
        ),
        Index(
            "uq_project_agent_one_director",
            "project_id",
            unique=True,
            postgresql_where=text("agent_role = 'director'"),
        ),
    )


class Task(Base):
    __tablename__ = "task"

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    parent_task_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    manager_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    assignee_name: Mapped[str | None] = mapped_column(Text)
    # The only worker the task may be offered to; any worker of the team if empty.
    reserved_for_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="created")
    # Consecutive failures, reset on success (ADR 0007, max_attempts).
    attempt_count: Mapped[int] = mapped_column(Integer, server_default="0")
    # Cumulative failures over the task's life, never reset (ADR 0007).
    failure_count: Mapped[int] = mapped_column(Integer, server_default="0")
    requires_human_approval: Mapped[bool] = mapped_column(Boolean, server_default="false")
    deliverable_ref: Mapped[str | None] = mapped_column(Text)
    # How far the task climbed because of its failures (ADR 0007): never lowered.
    escalation: Mapped[str] = mapped_column(Text, server_default="none")
    # The place it was escalated from: the agent there does not settle it from another.
    escalated_from_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    # The manager's last words on the task: untrusted data, never an instruction.
    feedback: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        ForeignKeyConstraint(["parent_task_id", "project_id"], ["task.id", "task.project_id"]),
        ForeignKeyConstraint(
            ["manager_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_task_manager_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["assignee_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_task_assignee_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["reserved_for_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_task_reserved_for_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["escalated_from_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_task_escalated_from_id_project_agent",
        ),
        CheckConstraint(sql_in("status", TASK_STATUSES), name="status"),
        CheckConstraint(sql_in("escalation", TASK_ESCALATIONS), name="escalation"),
        CheckConstraint("parent_task_id <> id", name="not_own_parent"),
        CheckConstraint("attempt_count >= 0 AND failure_count >= 0", name="counts_not_negative"),
    )


class TaskDependency(Base):
    __tablename__ = "task_dependency"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    task_id: Mapped[uuid.UUID] = mapped_column(UUID)
    depends_on_task_id: Mapped[uuid.UUID] = mapped_column(UUID)

    __table_args__ = (
        PrimaryKeyConstraint("task_id", "depends_on_task_id"),
        # Both tasks belong to the same project.
        ForeignKeyConstraint(
            ["task_id", "project_id"],
            ["task.id", "task.project_id"],
            name="fk_task_dependency_task_id_task",
        ),
        ForeignKeyConstraint(
            ["depends_on_task_id", "project_id"],
            ["task.id", "task.project_id"],
            name="fk_task_dependency_depends_on_task_id_task",
        ),
        CheckConstraint("task_id <> depends_on_task_id", name="not_self"),
    )


class Message(Base):
    __tablename__ = "message"

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    channel: Mapped[str] = mapped_column(Text)
    sender_id: Mapped[uuid.UUID] = mapped_column(UUID)
    sender_name: Mapped[str] = mapped_column(Text)
    recipient_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    recipient_name: Mapped[str | None] = mapped_column(Text)
    # The manager or director whose team the ``team`` channel is.
    team_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    # Untrusted data written by an agent, never an instruction.
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["sender_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_message_sender_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["recipient_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_message_recipient_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["team_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_message_team_id_project_agent",
        ),
        CheckConstraint("(channel = 'team') = (team_id IS NOT NULL)", name="team_only_if_team"),
        CheckConstraint(sql_in("channel", MESSAGE_CHANNELS), name="channel"),
        CheckConstraint(
            "(channel = 'direct') = (recipient_id IS NOT NULL)", name="recipient_only_if_direct"
        ),
        # Ids are in order of time. Nothing deletes a message: every read is a page.
        Index("ix_message_project_id_channel_id", "project_id", "channel", "id"),
        Index("ix_message_team_id_id", "team_id", "id"),
        Index("ix_message_sender_id_created_at", "sender_id", "created_at"),
    )


class Approval(Base):
    __tablename__ = "approval"

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    requested_by_id: Mapped[uuid.UUID] = mapped_column(UUID)
    requested_by_name: Mapped[str] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    kind: Mapped[str] = mapped_column(Text)
    # The commit the decision applies to: a new commit voids the approval.
    commit_sha: Mapped[str | None] = mapped_column(Text)
    # Sensitive-action rules matched by the server's analysis, or a reviewer's flag.
    matched_rules: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    # The server's analysis of the diff, shown to the approver.
    analysis: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # What the approval executes, exactly as shown to the approver: a plan's tasks or a
    # reorganization's changes. Written by an agent: untrusted.
    # SQL NULL when absent, never a JSON null, which the constraint below would let pass.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # The requesting agent's justification: untrusted text.
    justification: Mapped[str | None] = mapped_column(Text)
    decided_by_operator_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    decided_by_name: Mapped[str | None] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(Text, server_default="pending")
    comment: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        ForeignKeyConstraint(
            ["requested_by_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_approval_requested_by_id_project_agent",
        ),
        ForeignKeyConstraint(["task_id", "project_id"], ["task.id", "task.project_id"]),
        # The deciding human is a member of the project; the role check is the server's.
        ForeignKeyConstraint(
            ["project_id", "decided_by_operator_id"],
            ["membership.project_id", "membership.operator_id"],
            name="fk_approval_decided_by_membership",
        ),
        CheckConstraint(sql_in("kind", APPROVAL_KINDS), name="kind"),
        CheckConstraint(sql_in("decision", APPROVAL_DECISIONS), name="decision"),
        CheckConstraint(
            "kind NOT IN ('merge_main', 'sensitive_action') OR commit_sha IS NOT NULL",
            name="commit_sha_required",
        ),
        CheckConstraint("commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'", name="commit_sha_format"),
        CheckConstraint(
            "matched_rules <@ ARRAY[{}]::text[]".format(
                ", ".join(f"'{rule}'" for rule in SENSITIVE_RULES)
            ),
            name="matched_rules_known",
        ),
        CheckConstraint(
            "(decision = 'pending') = (decided_at IS NULL)"
            " AND (decision IN ('approved', 'rejected')) = (decided_by_operator_id IS NOT NULL)",
            name="decided_by_a_human",
        ),
        CheckConstraint(
            "kind NOT IN ('plan', 'reorganization') OR payload IS NOT NULL",
            name="payload_required",
        ),
        CheckConstraint("kind <> 'sensitive_action' OR task_id IS NOT NULL", name="task_required"),
        Index("ix_approval_project_id_decision", "project_id", "decision"),
        # One pending plan per project, one pending decision per task.
        Index(
            "uq_approval_pending_plan",
            "project_id",
            unique=True,
            postgresql_where=text("kind = 'plan' AND decision = 'pending'"),
        ),
        Index(
            "uq_approval_pending_task",
            "task_id",
            unique=True,
            postgresql_where=text("kind = 'sensitive_action' AND decision = 'pending'"),
        ),
    )


class ForgeRepository(Base):
    """The repository a project's work goes to. Written by the instance's administrator
    only: the server's role may read it, not change it (docs/hosting/forge.md)."""

    __tablename__ = "forge_repository"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"), primary_key=True)
    forge: Mapped[str] = mapped_column(Text)
    # Lowercase owner/name.
    repository: Mapped[str] = mapped_column(Text)
    merge_method: Mapped[str] = mapped_column(Text, server_default="merge")
    # Without any check on the forge, nothing is merged.
    requires_checks: Mapped[bool] = mapped_column(Boolean, server_default="true")
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint("forge", "repository"),
        CheckConstraint(sql_in("forge", FORGES), name="forge"),
        CheckConstraint(sql_in("merge_method", MERGE_METHODS), name="merge_method"),
        CheckConstraint("repository = lower(repository)", name="repository_lowercase"),
    )


class Delivery(Base):
    """The last work received for a task, on its way to the forge."""

    __tablename__ = "delivery"

    task_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    commit_sha: Mapped[str] = mapped_column(Text)
    # Submitted for review; otherwise work in progress.
    final: Mapped[bool] = mapped_column(Boolean, server_default="false")
    status: Mapped[str] = mapped_column(Text, server_default="received")
    matched_rules: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    analysis: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # What the work changes, as Git shows it; written by an agent.
    patch: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    branch_round: Mapped[int] = mapped_column(Integer, server_default="1")
    pushed_sha: Mapped[str | None] = mapped_column(Text)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pull_number: Mapped[int | None] = mapped_column(Integer)
    # The reviewer that accepted the work, and when the merge could start.
    accepted_by_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The connector's last word: why it waits, retries or refused. No text by an agent.
    detail: Mapped[str | None] = mapped_column(Text)
    error_count: Mapped[int] = mapped_column(Integer, server_default="0")
    next_try_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["task_id", "project_id"],
            ["task.id", "task.project_id"],
            name="fk_delivery_task_id_task",
        ),
        ForeignKeyConstraint(
            ["accepted_by_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_delivery_accepted_by_id_project_agent",
        ),
        CheckConstraint(sql_in("status", DELIVERY_STATUSES), name="status"),
        CheckConstraint("commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'", name="commit_sha_format"),
        CheckConstraint(
            "status <> 'merging' OR (final AND accepted_by_id IS NOT NULL"
            " AND accepted_at IS NOT NULL)",
            name="merging_was_accepted",
        ),
        Index("ix_delivery_status_next_try_at", "status", "next_try_at"),
    )


class WakeRequest(Base):
    """A subordinate's request to wake its direct superior (ADR 0007, wake quota).

    Requests beyond the quota stay here until delivered: never dropped.
    """

    __tablename__ = "wake_request"

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("project.id"))
    kind: Mapped[str] = mapped_column(Text)
    # Empty when the server itself wakes the agent (an event).
    from_agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    from_agent_name: Mapped[str | None] = mapped_column(Text)
    # For an event an agent's daemon can repeat at will (its presence): that agent. One such
    # event waits at a time, and a quota applies.
    about_agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    to_agent_id: Mapped[uuid.UUID] = mapped_column(UUID)
    to_agent_name: Mapped[str] = mapped_column(Text)
    # Untrusted data written by an agent, never an instruction.
    reason: Mapped[str] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        ForeignKeyConstraint(
            ["from_agent_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_wake_request_from_agent_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["to_agent_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_wake_request_to_agent_id_project_agent",
        ),
        ForeignKeyConstraint(
            ["about_agent_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_wake_request_about_agent_id_project_agent",
        ),
        CheckConstraint("from_agent_id <> to_agent_id", name="not_self"),
        CheckConstraint("about_agent_id IS NULL OR kind = 'event'", name="about_only_if_event"),
        CheckConstraint(sql_in("kind", WAKE_KINDS), name="kind"),
        CheckConstraint("(kind = 'event') = (from_agent_id IS NULL)", name="event_from_server"),
        Index("ix_wake_request_from_agent_id_requested_at", "from_agent_id", "requested_at"),
        Index(
            "ix_wake_request_pending",
            "to_agent_id",
            "requested_at",
            postgresql_where=text("delivered_at IS NULL"),
        ),
        Index(
            "uq_wake_request_pending_about",
            "to_agent_id",
            "about_agent_id",
            unique=True,
            postgresql_where=text("delivered_at IS NULL AND about_agent_id IS NOT NULL"),
        ),
    )


class AuditEvent(Base):
    """The audit log: append-only and hash-chained (docs/internals/audit-log.md).

    Write it only through ``swairm_server.audit.record_event``. The database refuses
    updates, deletes and truncation (migration 0002).
    """

    __tablename__ = "audit_event"

    # A sequence rather than a UUID: the chain needs a strict order, and a gap is visible.
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("project.id"))
    actor_type: Mapped[str] = mapped_column(Text)
    # Not a foreign key: the actor may be an operator, an agent or the system.
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID)
    actor_name: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created_at()
    # Hash of the previous entry; empty for the first entry only.
    previous_hash: Mapped[str | None] = mapped_column(Text)
    # SHA-256 of this entry's canonical serialization, previous_hash included.
    hash: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(sql_in("actor_type", AUDIT_ACTOR_TYPES), name="actor_type"),
        CheckConstraint("(actor_type = 'system') = (actor_id IS NULL)", name="actor_id_set"),
        CheckConstraint(f"hash ~ '{SHA256_HEX}'", name="hash_format"),
        CheckConstraint(f"previous_hash ~ '{SHA256_HEX}'", name="previous_hash_format"),
        # The chain cannot fork: each entry has at most one successor.
        UniqueConstraint("previous_hash"),
        # Only one first entry.
        Index(
            "uq_audit_event_one_first_entry",
            text("(previous_hash IS NULL)"),
            unique=True,
            postgresql_where=text("previous_hash IS NULL"),
        ),
    )
