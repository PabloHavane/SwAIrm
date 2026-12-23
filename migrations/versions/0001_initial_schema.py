"""Alpha data model: initial schema.

Revision ID: 0001
Revises:
Create Date: 2026-12-20

Hand-reviewed. Tables, values and integrity rules: docs/concepts/data-model.md and ADR 0009.
The append-only protection of audit_event comes with its own migration (#18).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "operator",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_operator")),
    )
    op.create_index(
        "uq_operator_email_lower", "operator", [sa.literal_column("lower(email)")], unique=True
    )
    op.create_table(
        "daemon",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("operator_id", sa.UUID(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["operator_id"], ["operator.id"], name=op.f("fk_daemon_operator_id_operator")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_daemon")),
        sa.UniqueConstraint("id", "operator_id", name=op.f("uq_daemon_id_operator_id")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_daemon_token_hash")),
    )
    op.create_table(
        "project",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("workspace_type", sa.Text(), server_default="git", nullable=False),
        sa.Column("workspace_ref", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("max_direct_reports", sa.Integer(), server_default="5", nullable=False),
        sa.Column("max_depth", sa.Integer(), server_default="3", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="3", nullable=False),
        sa.Column("max_failures", sa.Integer(), server_default="6", nullable=False),
        sa.Column("max_failures_human", sa.Integer(), server_default="9", nullable=False),
        sa.Column("wake_quota", sa.Integer(), server_default="6", nullable=False),
        sa.Column(
            "wake_grouping_window",
            postgresql.INTERVAL(),
            server_default=sa.text("'2 minutes'::interval"),
            nullable=False,
        ),
        sa.Column(
            "fallback_wake_interval",
            postgresql.INTERVAL(),
            server_default=sa.text("'30 minutes'::interval"),
            nullable=False,
        ),
        sa.Column(
            "approval_timeout",
            postgresql.INTERVAL(),
            server_default=sa.text("'24 hours'::interval"),
            nullable=False,
        ),
        sa.Column("large_diff_lines", sa.Integer(), server_default="1000", nullable=False),
        sa.Column("large_diff_deleted_files", sa.Integer(), server_default="20", nullable=False),
        sa.Column("lead_owner_id", sa.UUID(), nullable=False),
        sa.Column("lead_owner_name", sa.Text(), nullable=False),
        sa.Column("interim_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('active', 'standby', 'archived')", name=op.f("ck_project_status")
        ),
        sa.CheckConstraint(
            "wake_grouping_window > interval '0' AND fallback_wake_interval > interval '0'"
            " AND approval_timeout > interval '0'",
            name=op.f("ck_project_positive_durations"),
        ),
        sa.CheckConstraint("workspace_type IN ('git')", name=op.f("ck_project_workspace_type")),
        sa.CheckConstraint(
            "0 < max_attempts AND max_attempts < max_failures"
            " AND max_failures < max_failures_human",
            name=op.f("ck_project_failure_ladder"),
        ),
        sa.CheckConstraint(
            "large_diff_lines BETWEEN 1 AND 1000 AND large_diff_deleted_files BETWEEN 1 AND 20",
            name=op.f("ck_project_large_diff_not_raised"),
        ),
        sa.CheckConstraint(
            "max_direct_reports > 0 AND max_depth > 0 AND wake_quota > 0",
            name=op.f("ck_project_positive_limits"),
        ),
        sa.ForeignKeyConstraint(
            ["lead_owner_id"], ["operator.id"], name=op.f("fk_project_lead_owner_id_operator")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project")),
    )
    op.create_table(
        "agent",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("operator_id", sa.UUID(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("daemon_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("runtime", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="offline", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('online', 'offline', 'paused', 'stopped')", name=op.f("ck_agent_status")
        ),
        sa.ForeignKeyConstraint(
            ["daemon_id", "operator_id"],
            ["daemon.id", "daemon.operator_id"],
            name=op.f("fk_agent_daemon_id_operator_id_daemon"),
        ),
        sa.ForeignKeyConstraint(
            ["operator_id"], ["operator.id"], name=op.f("fk_agent_operator_id_operator")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent")),
    )
    op.create_table(
        "audit_event",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=True),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column("actor_name", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=True),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("previous_hash", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(actor_type = 'system') = (actor_id IS NULL)", name=op.f("ck_audit_event_actor_id_set")
        ),
        sa.CheckConstraint(
            "actor_type IN ('operator', 'agent', 'system')", name=op.f("ck_audit_event_actor_type")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_audit_event_project_id_project")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_event")),
    )
    op.create_table(
        "membership",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("operator_id", sa.UUID(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('owner', 'maintainer', 'developer', 'observer')",
            name=op.f("ck_membership_role"),
        ),
        sa.ForeignKeyConstraint(
            ["operator_id"], ["operator.id"], name=op.f("fk_membership_operator_id_operator")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_membership_project_id_project")
        ),
        sa.PrimaryKeyConstraint("project_id", "operator_id", name=op.f("pk_membership")),
    )
    op.create_table(
        "project_agent",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("agent_name", sa.Text(), nullable=False),
        sa.Column("agent_role", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.Column("reports_to_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "agent_role <> 'director' OR reports_to_id IS NULL",
            name=op.f("ck_project_agent_director_reports_to_nobody"),
        ),
        sa.CheckConstraint(
            "agent_role IN ('director', 'manager', 'worker')",
            name=op.f("ck_project_agent_agent_role"),
        ),
        sa.CheckConstraint("reports_to_id <> id", name=op.f("ck_project_agent_not_own_superior")),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["agent.id"], name=op.f("fk_project_agent_agent_id_agent")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_project_agent_project_id_project")
        ),
        sa.ForeignKeyConstraint(
            ["reports_to_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name=op.f("fk_project_agent_reports_to_id_project_id_project_agent"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_agent")),
        sa.UniqueConstraint("id", "project_id", name=op.f("uq_project_agent_id_project_id")),
        sa.UniqueConstraint(
            "project_id", "agent_id", name=op.f("uq_project_agent_project_id_agent_id")
        ),
    )
    op.create_index(
        "uq_project_agent_one_director",
        "project_agent",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("agent_role = 'director'"),
    )
    op.create_table(
        "message",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("sender_id", sa.UUID(), nullable=False),
        sa.Column("sender_name", sa.Text(), nullable=False),
        sa.Column("recipient_id", sa.UUID(), nullable=True),
        sa.Column("recipient_name", sa.Text(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(channel = 'direct') = (recipient_id IS NOT NULL)",
            name=op.f("ck_message_recipient_only_if_direct"),
        ),
        sa.CheckConstraint(
            "channel IN ('logbook', 'team', 'direct')", name=op.f("ck_message_channel")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_message_project_id_project")
        ),
        sa.ForeignKeyConstraint(
            ["recipient_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_message_recipient_id_project_agent",
        ),
        sa.ForeignKeyConstraint(
            ["sender_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_message_sender_id_project_agent",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_message")),
    )
    op.create_index(
        "ix_message_project_id_channel_created_at",
        "message",
        ["project_id", "channel", "created_at"],
        unique=False,
    )
    op.create_table(
        "task",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("parent_task_id", sa.UUID(), nullable=True),
        sa.Column("manager_id", sa.UUID(), nullable=True),
        sa.Column("assignee_id", sa.UUID(), nullable=True),
        sa.Column("assignee_name", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="created", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failure_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("requires_human_approval", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("deliverable_ref", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('created', 'ready', 'assigned', 'in_progress', 'in_review',"
            " 'awaiting_approval', 'done', 'failed', 'cancelled')",
            name=op.f("ck_task_status"),
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND failure_count >= 0", name=op.f("ck_task_counts_not_negative")
        ),
        sa.CheckConstraint("parent_task_id <> id", name=op.f("ck_task_not_own_parent")),
        sa.ForeignKeyConstraint(
            ["assignee_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_task_assignee_id_project_agent",
        ),
        sa.ForeignKeyConstraint(
            ["manager_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_task_manager_id_project_agent",
        ),
        sa.ForeignKeyConstraint(
            ["parent_task_id", "project_id"],
            ["task.id", "task.project_id"],
            name=op.f("fk_task_parent_task_id_project_id_task"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_task_project_id_project")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task")),
        sa.UniqueConstraint("id", "project_id", name=op.f("uq_task_id_project_id")),
    )
    op.create_table(
        "wake_request",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("from_agent_id", sa.UUID(), nullable=False),
        sa.Column("from_agent_name", sa.Text(), nullable=False),
        sa.Column("to_agent_id", sa.UUID(), nullable=False),
        sa.Column("to_agent_name", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("from_agent_id <> to_agent_id", name=op.f("ck_wake_request_not_self")),
        sa.ForeignKeyConstraint(
            ["from_agent_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_wake_request_from_agent_id_project_agent",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_wake_request_project_id_project")
        ),
        sa.ForeignKeyConstraint(
            ["to_agent_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_wake_request_to_agent_id_project_agent",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wake_request")),
    )
    op.create_index(
        "ix_wake_request_from_agent_id_requested_at",
        "wake_request",
        ["from_agent_id", "requested_at"],
        unique=False,
    )
    op.create_index(
        "ix_wake_request_pending",
        "wake_request",
        ["to_agent_id", "requested_at"],
        unique=False,
        postgresql_where=sa.text("delivered_at IS NULL"),
    )
    op.create_table(
        "approval",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("requested_by_id", sa.UUID(), nullable=False),
        sa.Column("requested_by_name", sa.Text(), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("task_id", sa.UUID(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.Text(), nullable=True),
        sa.Column(
            "matched_rules", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column("analysis", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("justification", sa.Text(), nullable=True),
        sa.Column("decided_by_operator_id", sa.UUID(), nullable=True),
        sa.Column("decided_by_name", sa.Text(), nullable=True),
        sa.Column("decision", sa.Text(), server_default="pending", nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(decision = 'pending') = (decided_at IS NULL)"
            " AND (decision = 'pending') = (decided_by_operator_id IS NULL)",
            name=op.f("ck_approval_decided_by_a_human"),
        ),
        sa.CheckConstraint(
            "commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'",
            name=op.f("ck_approval_commit_sha_format"),
        ),
        sa.CheckConstraint(
            "decision IN ('pending', 'approved', 'rejected')", name=op.f("ck_approval_decision")
        ),
        sa.CheckConstraint(
            "kind IN ('plan', 'reorganization', 'merge_main', 'sensitive_action')",
            name=op.f("ck_approval_kind"),
        ),
        sa.CheckConstraint(
            "kind NOT IN ('merge_main', 'sensitive_action') OR commit_sha IS NOT NULL",
            name=op.f("ck_approval_commit_sha_required"),
        ),
        sa.CheckConstraint(
            "matched_rules <@ ARRAY['S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9',"
            " 'large_diff', 'flag']::text[]",
            name=op.f("ck_approval_matched_rules_known"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "decided_by_operator_id"],
            ["membership.project_id", "membership.operator_id"],
            name="fk_approval_decided_by_membership",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_approval_project_id_project")
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name="fk_approval_requested_by_id_project_agent",
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "project_id"],
            ["task.id", "task.project_id"],
            name=op.f("fk_approval_task_id_project_id_task"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval")),
    )
    op.create_index(
        "ix_approval_project_id_decision", "approval", ["project_id", "decision"], unique=False
    )
    op.create_table(
        "task_dependency",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("depends_on_task_id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "task_id <> depends_on_task_id", name=op.f("ck_task_dependency_not_self")
        ),
        sa.ForeignKeyConstraint(
            ["depends_on_task_id", "project_id"],
            ["task.id", "task.project_id"],
            name="fk_task_dependency_depends_on_task_id_task",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_task_dependency_project_id_project")
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "project_id"],
            ["task.id", "task.project_id"],
            name="fk_task_dependency_task_id_task",
        ),
        sa.PrimaryKeyConstraint("task_id", "depends_on_task_id", name=op.f("pk_task_dependency")),
    )
    op.create_foreign_key(
        "fk_project_interim_project_agent",
        "project",
        "project_agent",
        ["interim_id", "id"],
        ["id", "project_id"],
    )
    op.create_foreign_key(
        "fk_project_lead_owner_membership",
        "project",
        "membership",
        ["id", "lead_owner_id"],
        ["project_id", "operator_id"],
        initially="DEFERRED",
        deferrable=True,
    )


def downgrade() -> None:
    op.drop_constraint("fk_project_lead_owner_membership", "project", type_="foreignkey")
    op.drop_constraint("fk_project_interim_project_agent", "project", type_="foreignkey")
    op.drop_table("task_dependency")
    op.drop_table("approval")
    op.drop_table("wake_request")
    op.drop_table("task")
    op.drop_table("message")
    op.drop_table("project_agent")
    op.drop_table("membership")
    op.drop_table("audit_event")
    op.drop_table("agent")
    op.drop_table("project")
    op.drop_table("daemon")
    op.drop_table("operator")
