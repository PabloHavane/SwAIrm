"""Daemon registration, tokens and revocation, against the development database."""

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, pool, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from swairm_server.app import create_app
from swairm_server.auth import CSRF_HEADER, AuthSettings, token_hash
from swairm_server.daemons import TOKEN_PREFIX, LiveConnections, authenticate_daemon
from swairm_server.db.models import AuditEvent, Daemon

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple"  # noqa: S105 (test account only)


def _signed_in(client: TestClient, email: str) -> dict[str, str]:
    """Register and sign in; returns the CSRF header for state changes."""
    body = {"email": email, "password": PASSWORD, "display_name": email.split("@")[0]}
    assert client.post("/api/auth/register", json=body).status_code == 202
    response = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200
    return {CSRF_HEADER: response.json()["csrf_token"]}


@pytest.fixture
def client(server_url: str) -> Iterator[TestClient]:
    app = create_app(server_url, AuthSettings(registration="open"))
    with TestClient(app, base_url="https://testserver") as client:
        yield client


@pytest.fixture
def app_session(server_url: str) -> Iterator[Session]:
    """A session as the server's own role."""
    engine = create_engine(server_url, poolclass=pool.NullPool)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _register(client: TestClient, csrf: dict[str, str], name: str = "laptop") -> dict[str, str]:
    response = client.post("/api/daemons", json={"name": name}, headers=csrf)
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()  # type: ignore[no-any-return]


def test_the_token_is_shown_once_and_stored_as_a_hash(client: TestClient, engine: Engine) -> None:
    csrf = _signed_in(client, "ada@example.org")

    daemon = _register(client, csrf)

    token = daemon["token"]
    assert token.startswith(TOKEN_PREFIX)
    assert len(token) >= len(TOKEN_PREFIX) + 43  # 256 bits in base64url
    with Session(engine) as db:
        stored = db.scalars(select(Daemon)).one()
    assert stored.token_hash == token_hash(token)
    assert token not in stored.token_hash
    assert stored.operator_name == "ada"
    listed = client.get("/api/daemons").json()
    assert [entry["id"] for entry in listed] == [daemon["id"]]
    assert "token" not in listed[0]
    assert token not in client.get("/api/daemons").text


def test_tokens_are_unique(client: TestClient) -> None:
    csrf = _signed_in(client, "ada@example.org")

    tokens = {_register(client, csrf, f"d{i}")["token"] for i in range(5)}

    assert len(tokens) == 5


def test_registration_needs_a_session_and_the_csrf_token(client: TestClient) -> None:
    assert client.post("/api/daemons", json={"name": "x"}).status_code == 401
    _signed_in(client, "ada@example.org")
    assert client.post("/api/daemons", json={"name": "x"}).status_code == 403


@pytest.mark.parametrize("body", [{"name": ""}, {"name": " "}, {"name": "x" * 101}, {}])
def test_invalid_names_are_refused(client: TestClient, body: dict[str, str]) -> None:
    csrf = _signed_in(client, "ada@example.org")

    assert client.post("/api/daemons", json=body, headers=csrf).status_code == 422


def test_a_valid_token_authenticates_and_updates_last_seen(
    client: TestClient, app_session: Session
) -> None:
    csrf = _signed_in(client, "ada@example.org")
    token = _register(client, csrf)["token"]

    with app_session.begin():
        daemon = authenticate_daemon(app_session, token)
        assert daemon is not None
        assert daemon.last_seen_at is not None

    assert client.get("/api/daemons").json()[0]["last_seen_at"] is not None


@pytest.mark.parametrize(
    "token",
    ["", "swd_", "swd_unknown", "not-a-daemon-token", TOKEN_PREFIX + "x" * 200],
)
def test_unknown_tokens_do_not_authenticate(app_session: Session, token: str) -> None:
    with app_session.begin():
        assert authenticate_daemon(app_session, token) is None


def test_a_revoked_token_can_no_longer_connect(client: TestClient, app_session: Session) -> None:
    """Gate 1: a revoked daemon token is refused."""
    csrf = _signed_in(client, "ada@example.org")
    daemon = _register(client, csrf)

    response = client.post(f"/api/daemons/{daemon['id']}/revoke", headers=csrf)

    assert response.status_code == 204
    with app_session.begin():
        assert authenticate_daemon(app_session, daemon["token"]) is None
    assert client.get("/api/daemons").json()[0]["revoked_at"] is not None


def test_revocation_closes_live_connections_after_commit(
    client: TestClient, engine: Engine
) -> None:
    csrf = _signed_in(client, "ada@example.org")
    daemon = _register(client, csrf)
    daemon_id = uuid.UUID(daemon["id"])
    live: LiveConnections = client.app.state.live_connections  # type: ignore[attr-defined]
    seen: list[object] = []

    async def close() -> None:
        # The revocation is already committed when connections are closed.
        with Session(engine) as db:
            seen.append(db.scalar(select(Daemon.revoked_at).where(Daemon.id == daemon_id)))

    async def failing() -> None:
        raise RuntimeError("connection already gone")

    live.register(daemon_id, failing)
    live.register(daemon_id, close)
    other = uuid.uuid4()
    live.register(other, close)

    client.post(f"/api/daemons/{daemon['id']}/revoke", headers=csrf)

    assert len(seen) == 1
    assert seen[0] is not None
    assert live.count(daemon_id) == 0
    assert live.count(other) == 1


def test_a_forgotten_connection_is_not_closed() -> None:
    live = LiveConnections()
    daemon_id = uuid.uuid4()

    async def close() -> None:
        raise AssertionError("closed")

    forget = live.register(daemon_id, close)
    forget()

    assert live.count(daemon_id) == 0


def test_an_operator_cannot_see_or_revoke_another_operators_daemon(
    client: TestClient, engine: Engine
) -> None:
    ada = _signed_in(client, "ada@example.org")
    daemon = _register(client, ada)
    bob = _signed_in(client, "bob@example.org")

    assert client.get("/api/daemons").json() == []
    assert client.post(f"/api/daemons/{daemon['id']}/revoke", headers=bob).status_code == 404
    assert client.post(f"/api/daemons/{uuid.uuid4()}/revoke", headers=bob).status_code == 404
    with Session(engine) as db:
        assert db.scalars(select(Daemon.revoked_at)).one() is None


def test_revocation_is_audited_once(client: TestClient, engine: Engine) -> None:
    csrf = _signed_in(client, "ada@example.org")
    daemon = _register(client, csrf)

    for _ in range(2):
        assert client.post(f"/api/daemons/{daemon['id']}/revoke", headers=csrf).status_code == 204

    with Session(engine) as db:
        actions = list(db.scalars(select(AuditEvent.action).order_by(AuditEvent.id)))
    assert actions.count("daemon.registered") == 1
    assert actions.count("daemon.revoked") == 1


@pytest.mark.parametrize("table", ["daemon", "operator_session"])
def test_revocation_is_final_even_for_the_owner(
    client: TestClient, engine: Engine, table: str
) -> None:
    csrf = _signed_in(client, "ada@example.org")
    _register(client, csrf)
    with engine.begin() as connection:
        connection.execute(text(f"UPDATE {table} SET revoked_at = now()"))  # noqa: S608

    with engine.begin() as connection, pytest.raises(ProgrammingError, match="revocation is final"):
        connection.execute(text(f"UPDATE {table} SET revoked_at = NULL"))  # noqa: S608


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM daemon",
        "UPDATE daemon SET token_hash = repeat('0', 64)",
        "UPDATE daemon SET operator_id = operator_id",
    ],
)
def test_application_role_cannot_rewrite_daemons(app_session: Session, statement: str) -> None:
    with app_session.begin(), pytest.raises(ProgrammingError, match="permission"):
        app_session.execute(text(statement))
