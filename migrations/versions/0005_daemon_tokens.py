"""Daemon tokens: hash format, final revocation, narrower application rights.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-20

- daemon.token_hash must be a SHA-256 hex digest.
- Revocation is final: once revoked_at is set on a daemon or an operator session,
  a trigger refuses to change it, whoever runs the update.
- The application role may update only daemon.name, last_seen_at and revoked_at,
  and may no longer delete daemons: a daemon is revoked, never deleted.
See docs/operators/daemons.md.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHA256_HEX = "^[0-9a-f]{64}$"
TABLES = ("daemon", "operator_session")


def upgrade() -> None:
    op.create_check_constraint(
        op.f("ck_daemon_token_hash_format"), "daemon", f"token_hash ~ '{SHA256_HEX}'"
    )
    op.execute(
        """
        CREATE FUNCTION revocation_is_final() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
        BEGIN
            IF OLD.revoked_at IS NOT NULL
               AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
                RAISE EXCEPTION 'revocation is final: % %', TG_TABLE_NAME, OLD.id
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    for table in TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_revocation_is_final BEFORE UPDATE OF revoked_at"
            f" ON {table} FOR EACH ROW EXECUTE FUNCTION revocation_is_final()"
        )
    op.execute("REVOKE UPDATE, DELETE ON daemon FROM swairm_app")
    op.execute("GRANT UPDATE (name, last_seen_at, revoked_at) ON daemon TO swairm_app")


def downgrade() -> None:
    op.execute("REVOKE UPDATE ON daemon FROM swairm_app")
    op.execute("GRANT UPDATE, DELETE ON daemon TO swairm_app")
    for table in TABLES:
        op.execute(f"DROP TRIGGER {table}_revocation_is_final ON {table}")
    op.execute("DROP FUNCTION revocation_is_final()")
    op.drop_constraint(op.f("ck_daemon_token_hash_format"), "daemon", type_="check")
