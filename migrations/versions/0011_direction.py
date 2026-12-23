"""Who directs a project now.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23

- project.direction: the director, its interim while it is away, or nobody.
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


def downgrade() -> None:
    op.drop_constraint(op.f("ck_project_acting_interim"), "project", type_="check")
    op.drop_constraint(op.f("ck_project_direction"), "project", type_="check")
    op.drop_column("project", "direction")
