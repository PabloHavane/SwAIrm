"""Tasks reserved for one worker, and the last feedback on a task.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-23

- task.reserved_for_id: the only worker a published task may be offered to, chosen by
  its manager; NULL for any worker of the team.
- task.feedback: what the task's manager last wrote about it (a returned deliverable, a
  retry, an escalation), for the next worker or the superior. Untrusted text.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("task", sa.Column("reserved_for_id", sa.UUID(), nullable=True))
    op.add_column("task", sa.Column("feedback", sa.Text(), nullable=True))
    op.create_foreign_key(
        op.f("fk_task_reserved_for_id_project_agent"),
        "task",
        "project_agent",
        ["reserved_for_id", "project_id"],
        ["id", "project_id"],
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_task_reserved_for_id_project_agent"), "task", type_="foreignkey")
    op.drop_column("task", "feedback")
    op.drop_column("task", "reserved_for_id")
