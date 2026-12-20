"""The server's login role: set up by swairm-db, checked by the server at startup."""

from collections.abc import Iterator

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, make_url, pool, text

from swairm_server.app import create_app
from swairm_server.db.setup import (
    SERVER_ROLE,
    UnsafeDatabaseRole,
    alembic_config,
    check_server_role,
    latest_revision,
    main,
    setup_database,
)

pytestmark = pytest.mark.db

PASSWORD = "server-test-only-password-0123456789"  # noqa: S105 (test database only)


@pytest.fixture
def set_up(database_url: str, engine: Engine) -> Iterator[str]:
    """A migrated database with the server role; returns the role's URL."""
    setup_database(database_url, PASSWORD)
    yield _server_url(database_url, PASSWORD)
    with engine.begin() as connection:
        # Hand back what a test gave the role, so that it can be dropped.
        connection.execute(text(f"REASSIGN OWNED BY {SERVER_ROLE} TO CURRENT_USER"))
        connection.execute(text(f"DROP OWNED BY {SERVER_ROLE}"))
        connection.execute(text(f"DROP ROLE {SERVER_ROLE}"))
    command.downgrade(alembic_config(database_url), "base")


def _server_url(database_url: str, password: str) -> str:
    url = make_url(database_url).set(username=SERVER_ROLE, password=password)
    return url.render_as_string(hide_password=False)


def _check(url: str, database_url: str) -> None:
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            check_server_role(connection, latest_revision(alembic_config(database_url)))
    finally:
        engine.dispose()


def test_setup_creates_a_role_limited_to_the_application_group(
    set_up: str, database_url: str, engine: Engine
) -> None:
    _check(set_up, database_url)
    with engine.connect() as connection:
        groups = connection.execute(
            text(
                "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid"
                " JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = :name"
            ),
            {"name": SERVER_ROLE},
        ).scalars()
        password = connection.execute(
            text("SELECT rolpassword FROM pg_authid WHERE rolname = :name"), {"name": SERVER_ROLE}
        ).scalar_one()

    assert list(groups) == ["swairm_app"]
    assert password.startswith("SCRAM-SHA-256$")


def test_setup_again_resets_password_and_memberships(
    set_up: str, database_url: str, engine: Engine
) -> None:
    with engine.begin() as connection:
        connection.execute(text(f"GRANT pg_read_all_data TO {SERVER_ROLE}"))
        connection.execute(text(f"GRANT swairm_app TO {SERVER_ROLE} WITH ADMIN OPTION"))
        connection.execute(text(f"ALTER ROLE {SERVER_ROLE} CREATEDB"))
    new_password = PASSWORD + "-rotated"

    setup_database(database_url, new_password)

    _check(_server_url(database_url, new_password), database_url)
    with pytest.raises(Exception, match="password authentication failed"):
        _check(set_up, database_url)


def test_setup_refuses_a_short_password(database_url: str) -> None:
    with pytest.raises(ValueError, match="at least"):
        setup_database(database_url, "short")


def test_the_owner_is_refused(set_up: str, database_url: str) -> None:
    with pytest.raises(UnsafeDatabaseRole, match=r"superuser|owns"):
        _check(database_url, database_url)


@pytest.mark.parametrize(
    ("grant", "reason"),
    [
        (f"ALTER ROLE {SERVER_ROLE} SUPERUSER", "superuser"),
        (f"ALTER ROLE {SERVER_ROLE} CREATEROLE", "may create roles"),
        (f"ALTER ROLE {SERVER_ROLE} CREATEDB", "may create roles, databases"),
        (f"ALTER ROLE {SERVER_ROLE} REPLICATION", "replicate"),
        (f"ALTER ROLE {SERVER_ROLE} BYPASSRLS", "superuser or may create"),
        (f"REVOKE swairm_app FROM {SERVER_ROLE}", "not a member of swairm_app"),
        (f"GRANT pg_write_all_data TO {SERVER_ROLE}", "belongs to a role other"),
        ("GRANT pg_read_all_data TO swairm_app", "belongs to a role other"),
        (f"GRANT swairm_app TO {SERVER_ROLE} WITH ADMIN OPTION", "may grant it"),
        (f"GRANT UPDATE ON audit_event TO {SERVER_ROLE}", "privileges of its own"),
        (f"GRANT UPDATE (details) ON audit_event TO {SERVER_ROLE}", "privileges of its own"),
        (f"GRANT CREATE ON DATABASE swairm_test TO {SERVER_ROLE}", "may create schemas"),
        (f"GRANT CREATE ON SCHEMA public TO {SERVER_ROLE}", "may create objects"),
        (f"ALTER DATABASE swairm_test OWNER TO {SERVER_ROLE}", "owns the database"),
        (f"ALTER SCHEMA public OWNER TO {SERVER_ROLE}", "owns the public schema"),
        (f"ALTER TABLE operator OWNER TO {SERVER_ROLE}", "owns a table"),
        (f"ALTER FUNCTION audit_event_append_only() OWNER TO {SERVER_ROLE}", "owns a table"),
    ],
)
def test_extra_rights_are_refused(
    set_up: str, database_url: str, engine: Engine, grant: str, reason: str
) -> None:
    with engine.begin() as connection:
        connection.execute(text(grant))
    try:
        with pytest.raises(UnsafeDatabaseRole, match=reason):
            _check(set_up, database_url)
    finally:
        with engine.begin() as connection:
            connection.execute(text("REVOKE pg_read_all_data FROM swairm_app"))
            connection.execute(text("ALTER SCHEMA public OWNER TO pg_database_owner"))


def test_a_stale_schema_is_refused(set_up: str, database_url: str, engine: Engine) -> None:
    with engine.begin() as connection:
        head = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        connection.execute(text("UPDATE alembic_version SET version_num = '0001'"))
    try:
        with pytest.raises(UnsafeDatabaseRole, match="expected"):
            _check(set_up, database_url)
    finally:
        with engine.begin() as connection:
            connection.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": head})


def test_server_starts_with_its_role(set_up: str) -> None:
    with TestClient(create_app(set_up)) as client:
        assert client.get("/health").json() == {"status": "ok"}


def test_server_refuses_to_start_as_the_owner(set_up: str, database_url: str) -> None:
    with pytest.raises(UnsafeDatabaseRole), TestClient(create_app(database_url)):
        pass


def test_setup_command(
    set_up: str,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SWAIRM_DATABASE_URL", database_url)
    monkeypatch.setenv("SWAIRM_SERVER_DB_PASSWORD", PASSWORD)

    assert main(["setup"]) == 0
    assert "role swairm_server set" in capsys.readouterr().out
    monkeypatch.delenv("SWAIRM_SERVER_DB_PASSWORD")
    assert main(["setup"]) == 2
    assert main(["other"]) == 2
