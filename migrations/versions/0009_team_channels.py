"""One team channel per manager.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-23

- message.team_id: the manager or director whose team a ``team`` message is for. Only that
  channel has one. No message exists before this revision: nothing wrote any.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("message", sa.Column("team_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f("fk_message_team_id_project_agent"),
        "message",
        "project_agent",
        ["team_id", "project_id"],
        ["id", "project_id"],
    )
    op.create_check_constraint(
        op.f("ck_message_team_only_if_team"),
        "message",
        "(channel = 'team') = (team_id IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_message_team_only_if_team"), "message", type_="check")
    op.drop_constraint(op.f("fk_message_team_id_project_agent"), "message", type_="foreignkey")
    op.drop_column("message", "team_id")
