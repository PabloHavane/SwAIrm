"""Database setup: migrations, the server's login role and its startup check.

The server never connects as the database owner: the owner could disable the
audit log's triggers or rewrite any table. ``swairm-db setup`` runs once, as the
owner, before the server starts: it applies the migrations, then creates or
updates the ``swairm_server`` login role, a member of ``swairm_app`` only.
At startup the server checks its own role and refuses to run with more rights
than that, or against a schema that is not at the latest migration.
See docs/hosting/database-roles.md.
"""

import os
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy import Connection, create_engine, pool, text

SERVER_ROLE = "swairm_server"
APP_GROUP = "swairm_app"
MIN_PASSWORD_LENGTH = 24


class UnsafeDatabaseRole(RuntimeError):
    """The server's database role has more rights than it needs, or the schema is stale."""


def alembic_config(database_url: str) -> Config:
    """The Alembic configuration, from SWAIRM_ALEMBIC_CONFIG or ./alembic.ini."""
    path = Path(os.environ.get("SWAIRM_ALEMBIC_CONFIG", "alembic.ini"))
    if not path.is_file():
        raise RuntimeError(f"Alembic configuration not found: {path}")
    config = Config(str(path))
    config.attributes["database_url"] = database_url
    return config


def latest_revision(config: Config) -> str:
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("No migration found.")
    return head


def setup_database(owner_url: str, server_password: str) -> None:
    """Apply the migrations, then create or update the server's login role."""
    if len(server_password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"The server password must be at least {MIN_PASSWORD_LENGTH} characters.")
    command.upgrade(alembic_config(owner_url), "head")
    engine = create_engine(owner_url, poolclass=pool.NullPool)
    try:
        with engine.begin() as connection:
            _set_server_role(connection, server_password)
    finally:
        engine.dispose()


def _set_server_role(connection: Connection, password: str) -> None:
    driver = connection.connection.driver_connection
    if not isinstance(driver, psycopg.Connection):
        raise RuntimeError("The database URL must use the psycopg driver.")
    # Computed client-side: the password itself never reaches the server's logs.
    verifier = driver.pgconn.encrypt_password(
        password.encode(), SERVER_ROLE.encode(), b"scram-sha-256"
    ).decode()
    role = sql.Identifier(SERVER_ROLE)
    exists = connection.execute(
        text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": SERVER_ROLE}
    ).first()
    verb = sql.SQL("ALTER ROLE") if exists else sql.SQL("CREATE ROLE")
    attributes = sql.SQL(
        "LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
    )
    statements = [
        sql.SQL("{} {} WITH {} PASSWORD {}").format(verb, role, attributes, sql.Literal(verifier))
    ]
    # Keep swairm_app as the role's only membership.
    others = connection.execute(
        text(
            "SELECT g.rolname FROM pg_auth_members m"
            " JOIN pg_roles g ON g.oid = m.roleid"
            " JOIN pg_roles u ON u.oid = m.member"
            " WHERE u.rolname = :name AND g.rolname <> :group"
        ),
        {"name": SERVER_ROLE, "group": APP_GROUP},
    ).scalars()
    statements += [
        sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(other), role) for other in others
    ]
    statements.append(sql.SQL("GRANT {} TO {}").format(sql.Identifier(APP_GROUP), role))
    statements.append(
        sql.SQL("REVOKE ADMIN OPTION FOR {} FROM {}").format(sql.Identifier(APP_GROUP), role)
    )
    with driver.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


_ROLE_CHECKS = (
    (
        "is a superuser or may create roles, databases or replicate",
        "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls"
        " FROM pg_roles WHERE rolname = current_user",
    ),
    (
        f"is not a member of {APP_GROUP}",
        f"SELECT NOT pg_has_role(current_user, '{APP_GROUP}', 'USAGE')",
    ),
    (
        f"belongs to a role other than {APP_GROUP}, or may grant it",
        "SELECT EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid"
        " JOIN pg_roles u ON u.oid = m.member"
        " WHERE (u.rolname = current_user AND (g.rolname <> 'swairm_app' OR m.admin_option))"
        " OR u.rolname = 'swairm_app')",
    ),
    (
        "holds privileges of its own on a table, a column or a function",
        "SELECT EXISTS (SELECT 1 FROM pg_class c, aclexplode(c.relacl) a"
        " WHERE a.grantee = current_user::regrole)"
        " OR EXISTS (SELECT 1 FROM pg_attribute t, aclexplode(t.attacl) a"
        " WHERE a.grantee = current_user::regrole)"
        " OR EXISTS (SELECT 1 FROM pg_proc p, aclexplode(p.proacl) a"
        " WHERE a.grantee = current_user::regrole)",
    ),
    (
        "may create schemas in the database",
        "SELECT has_database_privilege(current_database(), 'CREATE')",
    ),
    (
        "owns the database",
        "SELECT pg_has_role(current_user, datdba, 'USAGE')"
        " FROM pg_database WHERE datname = current_database()",
    ),
    (
        "owns the public schema",
        "SELECT pg_has_role(current_user, nspowner, 'USAGE')"
        " FROM pg_namespace WHERE nspname = 'public'",
    ),
    (
        "may create objects in the public schema",
        "SELECT has_schema_privilege('public', 'CREATE')",
    ),
    (
        "owns a table, a sequence or a function in the public schema",
        "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'public' AND pg_has_role(current_user, c.relowner, 'USAGE'))"
        " OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'public' AND pg_has_role(current_user, p.proowner, 'USAGE'))",
    ),
)


def check_server_role(connection: Connection, expected_revision: str) -> None:
    """Refuse a role with more rights than swairm_app, or a schema not at the latest revision.

    Fails closed: any problem, or an error while checking, raises.
    """
    problems = [
        reason for reason, query in _ROLE_CHECKS if connection.execute(text(query)).scalar()
    ]
    if problems:
        raise UnsafeDatabaseRole(
            "The server's database role "
            + "; ".join(problems)
            + " (docs/hosting/database-roles.md)."
        )
    current = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if current != [expected_revision]:
        raise UnsafeDatabaseRole(
            f"The database schema is at {current or 'no revision'}, expected {expected_revision}:"
            " run swairm-db setup first."
        )


def main(argv: Sequence[str] | None = None) -> int:
    """``swairm-db setup``: run as the database owner, before the server starts."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["setup"]:
        print("Usage: swairm-db setup", file=sys.stderr)
        return 2
    owner_url = os.environ.get("SWAIRM_DATABASE_URL")
    password = os.environ.get("SWAIRM_SERVER_DB_PASSWORD")
    if not owner_url or not password:
        print(
            "Set SWAIRM_DATABASE_URL (the owner's) and SWAIRM_SERVER_DB_PASSWORD.",
            file=sys.stderr,
        )
        return 2
    try:
        setup_database(owner_url, password)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    print(f"Database migrated; role {SERVER_ROLE} set.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
