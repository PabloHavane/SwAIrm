"""Connected repositories, and the way of each task's work to the forge.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-23

- forge_repository: written by the instance's administrator; the server only reads it.
- delivery: the last work of each task, checked, sent and merged by the server.
- project.sensitive_patterns: the project's own sensitive paths (rule S6).
- task.status may be merging.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BEFORE = "'created', 'ready', 'assigned', 'in_progress', 'in_review', 'awaiting_approval'"
_AFTER = "'done', 'failed', 'cancelled'"
_SHA = "^[0-9a-f]{40}([0-9a-f]{24})?$"


def _statuses(values: str) -> None:
    op.drop_constraint(op.f("ck_task_status"), "task", type_="check")
    op.create_check_constraint(op.f("ck_task_status"), "task", f"status IN ({values})")


def _time(name: str, now: bool = False) -> sa.Column[object]:
    default = sa.text("now()") if now else None
    return sa.Column(name, sa.DateTime(timezone=True), server_default=default, nullable=not now)


def upgrade() -> None:
    op.add_column(
        "project",
        sa.Column(
            "sensitive_patterns", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
    )
    _statuses(f"{_BEFORE}, 'merging', {_AFTER}")
    op.create_table(
        "forge_repository",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("forge", sa.Text(), nullable=False),
        sa.Column("repository", sa.Text(), nullable=False),
        sa.Column("merge_method", sa.Text(), server_default="merge", nullable=False),
        sa.Column("requires_checks", sa.Boolean(), server_default="true", nullable=False),
        _time("created_at", now=True),
        sa.CheckConstraint("forge IN ('github')", name=op.f("ck_forge_repository_forge")),
        sa.CheckConstraint(
            "merge_method IN ('merge', 'squash', 'rebase')",
            name=op.f("ck_forge_repository_merge_method"),
        ),
        sa.CheckConstraint(
            "repository = lower(repository)", name=op.f("ck_forge_repository_repository_lowercase")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_forge_repository_project_id_project")
        ),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_forge_repository")),
        sa.UniqueConstraint(
            "forge", "repository", name=op.f("uq_forge_repository_forge_repository")
        ),
    )
    op.create_table(
        "delivery",
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("commit_sha", sa.Text(), nullable=False),
        sa.Column("final", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("status", sa.Text(), server_default="received", nullable=False),
        sa.Column(
            "matched_rules", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column("analysis", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("patch", sa.LargeBinary(), nullable=True),
        sa.Column("branch_round", sa.Integer(), server_default="1", nullable=False),
        sa.Column("pushed_sha", sa.Text(), nullable=True),
        _time("pushed_at"),
        sa.Column("pull_number", sa.Integer(), nullable=True),
        sa.Column("accepted_by_id", sa.UUID(), nullable=True),
        _time("accepted_at"),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("error_count", sa.Integer(), server_default="0", nullable=False),
        _time("next_try_at", now=True),
        _time("updated_at", now=True),
        sa.CheckConstraint(
            "status IN ('received', 'sending', 'checked', 'merging', 'merged', 'refused')",
            name=op.f("ck_delivery_status"),
        ),
        sa.CheckConstraint(f"commit_sha ~ '{_SHA}'", name=op.f("ck_delivery_commit_sha_format")),
        sa.CheckConstraint(
            "status <> 'merging' OR (final AND accepted_by_id IS NOT NULL"
            " AND accepted_at IS NOT NULL)",
            name=op.f("ck_delivery_merging_was_accepted"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_delivery_project_id_project")
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "project_id"],
            ["task.id", "task.project_id"],
            name=op.f("fk_delivery_task_id_task"),
        ),
        sa.ForeignKeyConstraint(
            ["accepted_by_id", "project_id"],
            ["project_agent.id", "project_agent.project_id"],
            name=op.f("fk_delivery_accepted_by_id_project_agent"),
        ),
        sa.PrimaryKeyConstraint("task_id", name=op.f("pk_delivery")),
    )
    op.create_index("ix_delivery_status_next_try_at", "delivery", ["status", "next_try_at"])
    op.execute("GRANT SELECT ON forge_repository TO swairm_app")
    op.execute("GRANT SELECT, INSERT, UPDATE ON delivery TO swairm_app")


def downgrade() -> None:
    op.drop_table("delivery")
    op.drop_table("forge_repository")
    # Accepted, not merged: the previous schema has the work reviewed again.
    op.execute("UPDATE task SET status = 'in_review' WHERE status = 'merging'")
    _statuses(f"{_BEFORE}, {_AFTER}")
    op.drop_column("project", "sensitive_patterns")
