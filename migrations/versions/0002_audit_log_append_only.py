"""Audit log: entry hash, chain constraints, append-only enforcement.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20

- audit_event gains `hash`; both hashes must be lowercase SHA-256 hex; the chain
  cannot fork (unique previous_hash) and has a single first entry.
- Triggers refuse UPDATE, DELETE and TRUNCATE on audit_event, whoever runs them,
  and refuse an INSERT that does not extend the latest entry.
- `hash` is added NOT NULL without a default: this works because nothing wrote
  audit events before this revision (record_event comes with it).
- The `swairm_app` group role is what the server's login role belongs to: it may
  read and insert audit events, never change them. See docs/internals/audit-log.md.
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
        LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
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
    # A new entry must come after the latest one and link to it.
    op.execute(
        """
        CREATE FUNCTION audit_event_extends_chain() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
        DECLARE
            last_id bigint;
            last_hash text;
        BEGIN
            SELECT id, hash INTO last_id, last_hash
                FROM public.audit_event ORDER BY id DESC LIMIT 1;
            IF last_id IS NULL THEN
                IF NEW.previous_hash IS NOT NULL THEN
                    RAISE EXCEPTION 'audit_event: the first entry has no previous hash'
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.id <= last_id OR NEW.previous_hash IS DISTINCT FROM last_hash THEN
                RAISE EXCEPTION 'audit_event: an entry must extend the latest one'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_event_extends_chain BEFORE INSERT ON audit_event"
        " FOR EACH ROW EXECUTE FUNCTION audit_event_extends_chain()"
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
    # INSERT on every column but id: the sequence alone numbers the entries.
    op.execute(
        "GRANT INSERT (project_id, actor_type, actor_id, actor_name, action, target, details,"
        f" created_at, previous_hash, hash) ON audit_event TO {APP_ROLE}"
    )
    op.execute(f"GRANT SELECT ON audit_event TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON SEQUENCE audit_event_id_seq TO {APP_ROLE}")


def downgrade() -> None:
    # The role is cluster-wide: revoke what this database granted, and drop the
    # role only when nothing else in the cluster still depends on it.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'swairm_app') THEN
                REVOKE ALL ON ALL TABLES IN SCHEMA public FROM swairm_app;
                REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM swairm_app;
                BEGIN
                    DROP ROLE swairm_app;
                EXCEPTION WHEN dependent_objects_still_exist THEN
                    RAISE NOTICE 'role swairm_app kept: still used elsewhere in the cluster';
                END;
            END IF;
        END
        $$
        """
    )
    op.execute("DROP TRIGGER audit_event_extends_chain ON audit_event")
    op.execute("DROP FUNCTION audit_event_extends_chain()")
    op.execute("DROP TRIGGER audit_event_no_truncate ON audit_event")
    op.execute("DROP TRIGGER audit_event_no_update_delete ON audit_event")
    op.execute("DROP FUNCTION audit_event_append_only()")
    op.drop_index("uq_audit_event_one_first_entry", table_name="audit_event")
    op.drop_constraint(op.f("uq_audit_event_previous_hash"), "audit_event", type_="unique")
    op.drop_constraint(op.f("ck_audit_event_previous_hash_format"), "audit_event", type_="check")
    op.drop_constraint(op.f("ck_audit_event_hash_format"), "audit_event", type_="check")
    op.drop_column("audit_event", "hash")
