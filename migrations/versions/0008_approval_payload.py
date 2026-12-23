"""What an approval executes, and at most one pending request for the same thing.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-23

- approval.payload: a plan's tasks or a reorganization's changes, exactly as shown to the
  approver and executed on approval. Untrusted: written by an agent.
- A sensitive_action approval names its task.
- One pending plan per project, one pending sensitive_action per task.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "approval", sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_approval_payload_required"),
        "approval",
        "kind NOT IN ('plan', 'reorganization') OR payload IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_approval_task_required"),
        "approval",
        "kind <> 'sensitive_action' OR task_id IS NOT NULL",
    )
    op.create_index(
        "uq_approval_pending_plan",
        "approval",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'plan' AND decision = 'pending'"),
    )
    op.create_index(
        "uq_approval_pending_task",
        "approval",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'sensitive_action' AND decision = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_approval_pending_task", table_name="approval")
    op.drop_index("uq_approval_pending_plan", table_name="approval")
    op.drop_constraint(op.f("ck_approval_task_required"), "approval", type_="check")
    op.drop_constraint(op.f("ck_approval_payload_required"), "approval", type_="check")
    op.drop_column("approval", "payload")
