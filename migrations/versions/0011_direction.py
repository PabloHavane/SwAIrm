"""Who directs a project now, and requests cancelled by an emergency stop.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23

- project.direction: the director, its interim while it is away, or nobody.
- approval.decision may be cancelled: by the server, with a date but no human.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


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
    op.drop_constraint(op.f("ck_project_acting_interim"), "project", type_="check")
    op.drop_constraint(op.f("ck_project_direction"), "project", type_="check")
    op.drop_column("project", "direction")
