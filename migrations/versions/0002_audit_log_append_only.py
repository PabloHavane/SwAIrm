"""Audit log: entry hash, chain constraints, append-only enforcement.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20

- audit_event gains `hash`; both hashes must be lowercase SHA-256 hex; the chain
  cannot fork (unique previous_hash) and has a single first entry.
- Triggers refuse UPDATE, DELETE and TRUNCATE on audit_event, whoever runs them.
- The `swairm_app` group role is what the server's login role belongs to: it may
  read and insert audit events, never change them. See docs/audit-log.md.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHA256_HEX = "^[0-9a-f]{64}$"
APP_ROLE = "swairm_app"


def upgrade() -> None:
    op.add_column("audit_event", sa.Column("hash", sa.Text(), nullable=False))
    op.create_check_constraint(
        op.f("ck_audit_event_hash_format"), "audit_event", f"hash ~ '{SHA256_HEX}'"
    )
    op.create_check_constraint(
        op.f("ck_audit_event_previous_hash_format"),
        "audit_event",
        f"previous_hash ~ '{SHA256_HEX}'",
    )
    op.create_unique_constraint(
        op.f("uq_audit_event_previous_hash"), "audit_event", ["previous_hash"]
    )
    op.create_index(
        "uq_audit_event_one_first_entry",
        "audit_event",
        [sa.text("(previous_hash IS NULL)")],
        unique=True,
        postgresql_where=sa.text("previous_hash IS NULL"),
    )

    op.execute(
        """
        CREATE FUNCTION audit_event_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_event is append-only: % refused', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_event_no_update_delete BEFORE UPDATE OR DELETE ON audit_event"
        " FOR EACH ROW EXECUTE FUNCTION audit_event_append_only()"
    )
    op.execute(
        "CREATE TRIGGER audit_event_no_truncate BEFORE TRUNCATE ON audit_event"
        " FOR EACH STATEMENT EXECUTE FUNCTION audit_event_append_only()"
    )

    # Least privilege for the server: a group role, granted to its login role at deployment.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                CREATE ROLE {APP_ROLE} NOLOGIN;
            END IF;
        END
        $$
        """
    )
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, {APP_ROLE}")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON operator, daemon, agent, project, membership,"
        " project_agent, task, task_dependency, message, approval, wake_request"
        f" TO {APP_ROLE}"
    )
    op.execute(f"GRANT SELECT, INSERT ON audit_event TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON SEQUENCE audit_event_id_seq TO {APP_ROLE}")


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP_ROLE}")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {APP_ROLE}")
    op.execute(f"DROP ROLE IF EXISTS {APP_ROLE}")
    op.execute("DROP TRIGGER audit_event_no_truncate ON audit_event")
    op.execute("DROP TRIGGER audit_event_no_update_delete ON audit_event")
    op.execute("DROP FUNCTION audit_event_append_only()")
    op.drop_index("uq_audit_event_one_first_entry", table_name="audit_event")
    op.drop_constraint(op.f("uq_audit_event_previous_hash"), "audit_event", type_="unique")
    op.drop_constraint(op.f("ck_audit_event_previous_hash_format"), "audit_event", type_="check")
    op.drop_constraint(op.f("ck_audit_event_hash_format"), "audit_event", type_="check")
    op.drop_column("audit_event", "hash")
