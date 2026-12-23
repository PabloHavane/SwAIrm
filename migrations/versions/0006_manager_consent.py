"""An operator's consent to their agent being a manager.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-23

- project_agent.manager_consent_at records when the agent's operator personally agreed
  that it may be a manager in the project; NULL without consent. A manager costs its
  operator more tokens, so nobody else may decide it (docs/concepts/governance.md).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project_agent", sa.Column("manager_consent_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("project_agent", "manager_consent_at")
