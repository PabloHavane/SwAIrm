"""What operators ask of their daemons' agents on the server.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-23

- daemon.reported: what the daemon last said of its agents.
- daemon.hold: the operator's own pause, withdrawal or emergency stop.
- daemon.max_concurrent_tasks, max_task_minutes: the operator's limits, if any.
See docs/operators/operator-controls.md.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("reported", "hold", "max_concurrent_tasks", "max_task_minutes")
_CHECKS = {
    "reported": "reported IN ('online', 'paused', 'stopped')",
    "hold": "hold IN ('none', 'paused', 'withdrawn', 'stopped')",
    "max_concurrent_tasks": "max_concurrent_tasks BETWEEN 1 AND 32",
    "max_task_minutes": "max_task_minutes BETWEEN 1 AND 1440",
}


def upgrade() -> None:
    op.add_column(
        "daemon", sa.Column("reported", sa.Text(), server_default="online", nullable=False)
    )
    op.add_column("daemon", sa.Column("hold", sa.Text(), server_default="none", nullable=False))
    op.add_column("daemon", sa.Column("max_concurrent_tasks", sa.Integer(), nullable=True))
    op.add_column("daemon", sa.Column("max_task_minutes", sa.Integer(), nullable=True))
    for name, condition in _CHECKS.items():
        op.create_check_constraint(op.f(f"ck_daemon_{name}"), "daemon", condition)
    op.execute(f"GRANT UPDATE ({', '.join(_COLUMNS)}) ON daemon TO swairm_app")


def downgrade() -> None:
    op.execute(f"REVOKE UPDATE ({', '.join(_COLUMNS)}) ON daemon FROM swairm_app")
    for name in _COLUMNS:
        op.drop_constraint(op.f(f"ck_daemon_{name}"), "daemon", type_="check")
    for name in reversed(_COLUMNS):
        op.drop_column("daemon", name)
