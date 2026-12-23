"""Let the application role read the schema revision.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-20

At startup the server checks that the schema is at the latest revision before it
serves anything (docs/hosting/database-roles.md): its role needs to read alembic_version,
and nothing more on that table.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT SELECT ON alembic_version TO swairm_app")


def downgrade() -> None:
    op.execute("REVOKE ALL ON alembic_version FROM swairm_app")
