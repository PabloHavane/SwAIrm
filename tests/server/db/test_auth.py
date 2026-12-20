"""Operator accounts and sessions, end to end against the development database."""

import io
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, make_url, pool, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from swairm_server import operators, passwords
from swairm_server.app import create_app
from swairm_server.auth import CSRF_HEADER, SESSION_COOKIE, AuthSettings, create_operator
from swairm_server.db.models import AuditEvent, Operator, OperatorSession
from swairm_server.db.setup import SERVER_ROLE, alembic_config, setup_database
from swairm_server.passwords import needs_rehash

pytestmark = pytest.mark.db

SERVER_PASSWORD = "server-test-only-password-0123456789"  # noqa: S105 (test database only)
GOOD = "correct horse battery staple"
EMAIL = "ada@example.org"


@pytest.fixture
def server_url(database_url: str, engine: Engine) -> Iterator[str]:
    setup_database(database_url, SERVER_PASSWORD)
    url = make_url(database_url).set(username=SERVER_ROLE, password=SERVER_PASSWORD)
    yield url.render_as_string(hide_password=False)
    with engine.begin() as connection:
        connection.execute(text(f"DROP OWNED BY {SERVER_ROLE}"))
        connection.execute(text(f"DROP ROLE {SERVER_ROLE}"))
    command.downgrade(alembic_config(database_url), "base")


def _client(server_url: str, **settings: object) -> TestClient:
    app = create_app(server_url, AuthSettings(**settings))  # type: ignore[arg-type]
    # https: the session cookie is Secure, so the client only sends it back over TLS.
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def client(server_url: str) -> Iterator[TestClient]:
    with _client(server_url, registration="open") as client:
        yield client


def _register(client: TestClient, email: str = EMAIL, password: str = GOOD) -> int:
    body = {"email": email, "password": password, "display_name": "Ada"}
    return client.post("/api/auth/register", json=body).status_code


def _login(client: TestClient, email: str = EMAIL, password: str = GOOD) -> int:
    return client.post("/api/auth/login", json={"email": email, "password": password}).status_code


def _actions(engine: Engine) -> list[str]:
    with Session(engine) as db:
        return list(db.scalars(select(AuditEvent.action).order_by(AuditEvent.id)))


def test_registration_stores_an_argon2id_hash(client: TestClient, engine: Engine) -> None:
    assert _register(client) == 202

    with Session(engine) as db:
        operator = db.scalars(select(Operator)).one()
    assert operator.email == EMAIL
    assert operator.password_hash.startswith("$argon2id$")
    assert GOOD not in operator.password_hash
    assert _actions(engine) == ["operator.registered"]


def test_registration_does_not_reveal_a_taken_email(client: TestClient, engine: Engine) -> None:
    body = {"email": EMAIL, "password": GOOD, "display_name": "Ada"}
    first = client.post("/api/auth/register", json=body)
    second = client.post("/api/auth/register", json=body | {"email": "ADA@example.org"})

    assert (first.status_code, first.json()) == (second.status_code, second.json())
    with Session(engine) as db:
        assert len(db.scalars(select(Operator)).all()) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"email": EMAIL, "password": "short", "display_name": "Ada"},
        {"email": "no-at-sign", "password": GOOD, "display_name": "Ada"},
        {"email": EMAIL, "password": GOOD, "display_name": " "},
        {"email": EMAIL, "password": GOOD, "display_name": "Ada", "role": "owner"},
        {"email": EMAIL, "password": "x" * 257, "display_name": "Ada"},
    ],
)
def test_invalid_registrations_are_refused(client: TestClient, body: dict[str, str]) -> None:
    assert client.post("/api/auth/register", json=body).status_code == 422


def test_login_sets_a_locked_down_session_cookie(client: TestClient, engine: Engine) -> None:
    _register(client)

    response = client.post("/api/auth/login", json={"email": "ADA@example.org", "password": GOOD})

    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    for attribute in ("Secure", "HttpOnly", "SameSite=strict", "Path=/"):
        assert attribute.lower() in cookie.lower()
    assert "domain" not in cookie.lower()
    token = client.cookies[SESSION_COOKIE]
    with Session(engine) as db:
        stored = db.scalars(select(OperatorSession.token_hash)).one()
    assert token not in stored
    assert response.json()["csrf_token"] not in (token, stored)
    assert _actions(engine)[-1] == "auth.login_succeeded"


def test_failed_logins_are_generic(client: TestClient, engine: Engine) -> None:
    _register(client)

    wrong = client.post("/api/auth/login", json={"email": EMAIL, "password": GOOD + "!"})
    unknown = client.post("/api/auth/login", json={"email": "bob@example.org", "password": GOOD})

    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json())
    assert wrong.status_code == 401
    assert SESSION_COOKIE not in client.cookies
    assert _actions(engine) == ["operator.registered", "auth.login_failed"]


def test_state_changes_need_the_csrf_token(client: TestClient, engine: Engine) -> None:
    _register(client)
    _login(client)
    csrf = client.get("/api/auth/session").json()["csrf_token"]

    assert client.post("/api/auth/logout").status_code == 403
    assert client.post("/api/auth/logout", headers={CSRF_HEADER: "0" * 64}).status_code == 403
    assert client.post("/api/auth/logout", headers={CSRF_HEADER: csrf}).status_code == 204
    assert client.get("/api/auth/session").status_code == 401
    with Session(engine) as db:
        assert db.scalars(select(OperatorSession.revoked_at)).one() is not None
    assert _actions(engine)[-1] == "auth.logout"


def test_each_login_gets_a_new_session(client: TestClient) -> None:
    _register(client)
    _login(client)
    first = client.cookies[SESSION_COOKIE]
    _login(client)

    assert client.cookies[SESSION_COOKIE] != first


def test_a_session_cookie_is_useless_once_revoked(client: TestClient) -> None:
    _register(client)
    _login(client)
    token = client.cookies[SESSION_COOKIE]
    csrf = client.get("/api/auth/session").json()["csrf_token"]
    client.post("/api/auth/logout", headers={CSRF_HEADER: csrf})

    client.cookies.set(SESSION_COOKIE, token)
    assert client.get("/api/auth/session").status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE operator_session SET expires_at = now() - interval '1 second',"
        " created_at = now() - interval '13 hours'",
        "UPDATE operator_session SET last_seen_at = now() - interval '61 minutes'",
    ],
)
def test_expired_and_idle_sessions_are_refused(
    client: TestClient, engine: Engine, change: str
) -> None:
    _register(client)
    _login(client)
    with engine.begin() as connection:
        connection.execute(text(change))

    assert client.get("/api/auth/session").status_code == 401


def test_failed_logins_lock_the_account_for_a_while(server_url: str) -> None:
    with _client(
        server_url, registration="open", failed_logins_per_account=3, auth_attempts_per_minute=50
    ) as client:
        _register(client)
        codes = [_login(client, password=GOOD + "!") for _ in range(3)]
        codes.append(_login(client))
        other = _login(client, email="bob@example.org", password=GOOD)

    assert codes == [401, 401, 401, 429]
    assert other == 401


def test_sign_in_attempts_are_rate_limited_per_client(server_url: str) -> None:
    with _client(server_url, auth_attempts_per_minute=2) as client:
        codes = [_login(client, email=f"user{i}@example.org") for i in range(3)]

    assert codes == [401, 401, 429]


def test_the_database_refuses_a_plain_password(server_url: str) -> None:
    engine = create_engine(server_url, poolclass=pool.NullPool)
    try:
        with Session(engine) as db, pytest.raises(IntegrityError, match="argon2id"):
            db.add(Operator(email=EMAIL, display_name="Ada", password_hash=GOOD))
            db.flush()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM operator_session",
        "UPDATE operator_session SET token_hash = repeat('0', 64)",
        "UPDATE operator_session SET expires_at = now() + interval '1 year'",
    ],
)
def test_application_role_cannot_rewrite_sessions(server_url: str, statement: str) -> None:
    engine = create_engine(server_url, poolclass=pool.NullPool)
    try:
        with engine.begin() as connection, pytest.raises(ProgrammingError, match="permission"):
            connection.execute(text(statement))
    finally:
        engine.dispose()


def test_operator_command_creates_an_account(
    server_url: str,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SWAIRM_DATABASE_URL", server_url)
    monkeypatch.setattr("sys.stdin", io.StringIO(GOOD + "\n"))

    assert operators.main(["create", "--email", EMAIL, "--name", "Ada"]) == 0
    assert "Operator Ada created" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(GOOD + "\n"))
    assert operators.main(["create", "--email", EMAIL, "--name", "Ada"]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert operators.main(["create", "--email", "bob@example.org", "--name", "Bob"]) == 2
    assert _actions(engine) == ["operator.created"]

    with _client(server_url) as client:
        assert _login(client) == 200


def test_session_timestamps_are_consistent(client: TestClient, engine: Engine) -> None:
    _register(client)
    _login(client)
    with Session(engine) as db:
        row = db.scalars(select(OperatorSession)).one()

    assert row.expires_at - row.created_at == timedelta(hours=12)
    assert row.last_seen_at <= datetime.now(UTC)


def test_an_outdated_hash_is_upgraded_at_sign_in(client: TestClient, engine: Engine) -> None:
    _register(client)
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(GOOD)
    with engine.begin() as connection:
        connection.execute(text("UPDATE operator SET password_hash = :h"), {"h": weak})

    assert _login(client) == 200
    with Session(engine) as db:
        upgraded = db.scalars(select(Operator.password_hash)).one()
    assert upgraded != weak
    assert not needs_rehash(upgraded)


def test_a_concurrent_registration_of_the_same_email_loses_cleanly(
    server_url: str, engine: Engine
) -> None:
    """The first transaction holds the email; the second must not fail with an error."""
    app_engine = create_engine(server_url, poolclass=pool.NullPool)
    try:
        with Session(app_engine) as first, first.begin():
            assert create_operator(first, EMAIL, "Ada", GOOD) is not None
            with ThreadPoolExecutor(max_workers=1) as executor:

                def second() -> object:
                    with Session(app_engine) as db, db.begin():
                        return create_operator(db, EMAIL, "Ada", GOOD)

                # Blocks on the unique index until the first transaction commits.
                outcome = executor.submit(second)
                time.sleep(0.5)
                first.commit()
                assert outcome.result(timeout=30) is None
    finally:
        app_engine.dispose()
    with Session(engine) as db:
        assert len(db.scalars(select(Operator)).all()) == 1


def test_busy_hashing_answers_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("swairm_server.passwords._SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr("swairm_server.passwords.HASH_WAIT_SECONDS", 0.01)
    passwords._SLOTS.acquire()

    response = client.post("/api/auth/login", json={"email": EMAIL, "password": GOOD})

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
