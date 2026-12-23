"""Task escalations, and wakes caused by the server.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-23

- task.escalation: how far a failing task climbed (ADR 0007): none, superior, human.
- wake_request.kind: progress, escalation, or event. An event comes from the server, so
  from_agent_id and from_agent_name become optional. No row exists before this revision:
  nothing wrote any.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("task", sa.Column("escalation", sa.Text(), server_default="none", nullable=False))
    op.create_check_constraint(
        op.f("ck_task_escalation"), "task", "escalation IN ('none', 'superior', 'human')"
    )
    op.add_column("wake_request", sa.Column("kind", sa.Text(), nullable=False))
    op.alter_column("wake_request", "from_agent_id", nullable=True)
    op.alter_column("wake_request", "from_agent_name", nullable=True)
    op.create_check_constraint(
        op.f("ck_wake_request_kind"),
        "wake_request",
        "kind IN ('progress', 'escalation', 'event')",
    )
    op.create_check_constraint(
        op.f("ck_wake_request_event_from_server"),
        "wake_request",
        "(kind = 'event') = (from_agent_id IS NULL)",
    )


def downgrade() -> None:
    # The previous schema has no place for the server's own events.
    op.execute("DELETE FROM wake_request WHERE from_agent_id IS NULL")
    op.drop_constraint(op.f("ck_wake_request_event_from_server"), "wake_request", type_="check")
    op.drop_constraint(op.f("ck_wake_request_kind"), "wake_request", type_="check")
    op.alter_column("wake_request", "from_agent_name", nullable=False)
    op.alter_column("wake_request", "from_agent_id", nullable=False)
    op.drop_column("wake_request", "kind")
    op.drop_constraint(op.f("ck_task_escalation"), "task", type_="check")
    op.drop_column("task", "escalation")
