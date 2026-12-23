"""Operator authentication: password hash and sessions.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-20

- operator gains `password_hash`, which must be an Argon2id hash. It is added NOT
  NULL without a default: nothing created operators before this revision.
- operator_session holds signed-in sessions; only the SHA-256 of each session
  token is stored. The application role may read and create sessions, and update
  only last_seen_at and revoked_at; it cannot delete them. See docs/internals/authentication.md.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHA256_HEX = "^[0-9a-f]{64}$"


def upgrade() -> None:
    op.add_column("operator", sa.Column("password_hash", sa.Text(), nullable=False))
    op.create_check_constraint(
        op.f("ck_operator_password_hash_argon2id"),
        "operator",
        "password_hash LIKE '$argon2id$%'",
    )
    op.create_table(
        "operator_session",
        sa.Column("id", sa.UUID(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("operator_id", sa.UUID(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            f"token_hash ~ '{SHA256_HEX}'", name=op.f("ck_operator_session_token_hash_format")
        ),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_operator_session_expires_after_creation")
        ),
        sa.ForeignKeyConstraint(
            ["operator_id"],
            ["operator.id"],
            name=op.f("fk_operator_session_operator_id_operator"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_operator_session")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_operator_session_token_hash")),
    )
    op.execute("GRANT SELECT, INSERT ON operator_session TO swairm_app")
    op.execute("GRANT UPDATE (last_seen_at, revoked_at) ON operator_session TO swairm_app")


def downgrade() -> None:
    op.drop_table("operator_session")
    op.drop_constraint(op.f("ck_operator_password_hash_argon2id"), "operator", type_="check")
    op.drop_column("operator", "password_hash")
