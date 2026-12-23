"""Who directs a project now, and requests cancelled by an emergency stop.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23

- project.direction: the director, its interim while it is away, or nobody.
- task.escalated_from_id: the place a task was escalated from.
- wake_request.about_agent_id: the agent an event about presence concerns; one waits.
- approval.decision may be cancelled: by the server, with a date but no human.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLACES = (("task", "escalated_from_id"), ("wake_request", "about_agent_id"))


def upgrade() -> None:
    op.add_column(
        "project", sa.Column("direction", sa.Text(), server_default="director", nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_project_direction"), "project", "direction IN ('director', 'interim', 'none')"
    )
    op.create_check_constraint(
        op.f("ck_project_acting_interim"),
        "project",
        "direction <> 'interim' OR interim_id IS NOT NULL",
    )
    for table, column in _PLACES:
        op.add_column(table, sa.Column(column, sa.UUID(), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_{table}_{column}_project_agent"),
            table,
            "project_agent",
            [column, "project_id"],
            ["id", "project_id"],
        )
    op.create_check_constraint(
        op.f("ck_wake_request_about_only_if_event"),
        "wake_request",
        "about_agent_id IS NULL OR kind = 'event'",
    )
    op.create_index(
        "uq_wake_request_pending_about",
        "wake_request",
        ["to_agent_id", "about_agent_id"],
        unique=True,
        postgresql_where=sa.text("delivered_at IS NULL AND about_agent_id IS NOT NULL"),
    )
    _decisions(
        "decision IN ('pending', 'approved', 'rejected', 'cancelled')",
        "(decision = 'pending') = (decided_at IS NULL)"
        " AND (decision IN ('approved', 'rejected')) = (decided_by_operator_id IS NOT NULL)",
    )


def _decisions(values: str, decided: str) -> None:
    for name, condition in (("decision", values), ("decided_by_a_human", decided)):
        op.drop_constraint(op.f(f"ck_approval_{name}"), "approval", type_="check")
        op.create_check_constraint(op.f(f"ck_approval_{name}"), "approval", condition)


def downgrade() -> None:
    # The previous schema has no place for a request without a human's decision.
    op.execute("DELETE FROM approval WHERE decision = 'cancelled'")
    _decisions(
        "decision IN ('pending', 'approved', 'rejected')",
        "(decision = 'pending') = (decided_at IS NULL)"
        " AND (decision = 'pending') = (decided_by_operator_id IS NULL)",
    )
    op.drop_index("uq_wake_request_pending_about", table_name="wake_request")
    op.drop_constraint(op.f("ck_wake_request_about_only_if_event"), "wake_request", type_="check")
    for table, column in _PLACES:
        op.drop_constraint(op.f(f"fk_{table}_{column}_project_agent"), table, type_="foreignkey")
        op.drop_column(table, column)
    op.drop_constraint(op.f("ck_project_acting_interim"), "project", type_="check")
    op.drop_constraint(op.f("ck_project_direction"), "project", type_="check")
    op.drop_column("project", "direction")
