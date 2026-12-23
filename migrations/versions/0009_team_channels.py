"""One team channel per manager.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-23

- message.team_id: the manager or director whose team a ``team`` message is for. Only that
  channel has one. No message exists before this revision: nothing wrote any.
- Indexes for the pages of a channel and for the limit per sender.
- The server can no longer change or delete a message: the logbook stays as written.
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
    op.drop_index("ix_message_project_id_channel_created_at", "message")
    op.create_index("ix_message_project_id_channel_id", "message", ["project_id", "channel", "id"])
    op.create_index("ix_message_team_id_id", "message", ["team_id", "id"])
    op.create_index("ix_message_sender_id_created_at", "message", ["sender_id", "created_at"])
    op.execute("REVOKE UPDATE, DELETE ON message FROM swairm_app")


def downgrade() -> None:
    op.execute("GRANT UPDATE, DELETE ON message TO swairm_app")
    op.drop_index("ix_message_sender_id_created_at", "message")
    op.drop_index("ix_message_team_id_id", "message")
    op.drop_index("ix_message_project_id_channel_id", "message")
    op.create_index(
        "ix_message_project_id_channel_created_at",
        "message",
        ["project_id", "channel", "created_at"],
    )
    op.drop_constraint(op.f("ck_message_team_only_if_team"), "message", type_="check")
    op.drop_constraint(op.f("fk_message_team_id_project_agent"), "message", type_="foreignkey")
    op.drop_column("message", "team_id")
