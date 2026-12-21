"""The daemons' WebSocket endpoint, against the development database."""

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from swairm_server import daemon_link
from swairm_server.app import create_app
from swairm_server.auth import CSRF_HEADER, AuthSettings
from swairm_server.daemons import LiveConnections
from swairm_server.db.models import AuditEvent, Daemon
from swairm_shared import protocol

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple"  # noqa: S105 (test account only)
PATH = daemon_link.PATH
HELLO = {"type": "hello", "protocol": protocol.PROTOCOL_VERSION, "daemon_version": "0.0.0"}


def _client(server_url: str, **settings: Any) -> TestClient:
    limits = {"requests_per_minute": 10_000, "auth_attempts_per_minute": 10_000}
    app = create_app(server_url, AuthSettings(registration="open", **(limits | settings)))
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def client(server_url: str) -> Iterator[TestClient]:
    with _client(server_url) as client:
        yield client


def _daemon(
    client: TestClient, email: str = "ada@example.org"
) -> tuple[dict[str, str], dict[str, str]]:
    """Sign up, register a daemon; returns the CSRF header and the daemon."""
    body = {"email": email, "password": PASSWORD, "display_name": "Ada"}
    client.post("/api/auth/register", json=body)
    login = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    csrf = {CSRF_HEADER: login.json()["csrf_token"]}
    daemon = client.post("/api/daemons", json={"name": "laptop"}, headers=csrf).json()
    return csrf, daemon


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _closed(ws: Any) -> int:
    """Wait for the server to close the connection; returns the close code."""
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return int(message["code"])


def test_a_daemon_connects_and_keeps_a_heartbeat(client: TestClient, engine: Engine) -> None:
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        welcome = ws.receive_json()
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        live: LiveConnections = client.app.state.live_connections  # type: ignore[attr-defined]
        assert live.count(uuid.UUID(daemon["id"])) == 1

    assert welcome == {
        "type": "welcome",
        "protocol": protocol.PROTOCOL_VERSION,
        "daemon_id": daemon["id"],
        "heartbeat_seconds": protocol.HEARTBEAT_SECONDS,
    }
    assert pong == {"type": "pong"}
    with Session(engine) as db:
        assert db.scalar(select(Daemon.last_seen_at).where(Daemon.id == daemon["id"]))
    assert live.count(uuid.UUID(daemon["id"])) == 0


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "swd_unknown"},
        {"Authorization": "Basic c3dkX3g="},
        _auth("swd_" + "x" * 43),
        _auth("swd_" + "x" * 200),
    ],
)
def test_unknown_tokens_are_refused(client: TestClient, headers: dict[str, str]) -> None:
    with pytest.raises(WebSocketDenialResponse) as refused:
        client.websocket_connect(PATH, headers=headers).__enter__()
    assert refused.value.status_code == 401


def test_a_revoked_token_is_refused(client: TestClient) -> None:
    csrf, daemon = _daemon(client)
    client.post(f"/api/daemons/{daemon['id']}/revoke", headers=csrf)

    with pytest.raises(WebSocketDenialResponse) as refused:
        client.websocket_connect(PATH, headers=_auth(daemon["token"])).__enter__()
    assert refused.value.status_code == 401


def test_browsers_cannot_connect(client: TestClient) -> None:
    """A browser always sends Origin: a page cannot use a token it got hold of."""
    _, daemon = _daemon(client)
    headers = _auth(daemon["token"]) | {"Origin": "https://testserver"}

    with pytest.raises(WebSocketDenialResponse) as refused:
        client.websocket_connect(PATH, headers=headers).__enter__()
    assert refused.value.status_code == 403


def test_connection_attempts_are_rate_limited(server_url: str) -> None:
    with _client(server_url, auth_attempts_per_minute=3) as client:
        statuses = []
        for _ in range(4):
            with pytest.raises(WebSocketDenialResponse) as refused:
                client.websocket_connect(PATH, headers=_auth("swd_x")).__enter__()
            statuses.append(refused.value.status_code)
    assert statuses == [401, 401, 401, 429]
    assert refused.value.headers["Retry-After"] == "60"


def test_valid_reconnections_do_not_use_up_authentication_attempts(server_url: str) -> None:
    """Operators' logins share these attempts: only refused tokens count."""
    with _client(server_url, auth_attempts_per_minute=3) as client:
        _, daemon = _daemon(client)
        for _ in range(5):
            with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
                ws.send_json(HELLO)
                assert ws.receive_json()["type"] == "welcome"


@pytest.mark.parametrize(
    ("first", "code"),
    [
        ({"type": "ping"}, "unexpected_message"),
        (HELLO | {"protocol": protocol.PROTOCOL_VERSION + 1}, "unsupported_protocol"),
        ({"type": "hello"}, "malformed_message"),
        (HELLO | {"admin": True}, "malformed_message"),
        ({"type": "welcome"}, "malformed_message"),
    ],
)
def test_bad_first_messages_close_the_connection(
    client: TestClient, first: dict[str, object], code: str
) -> None:
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(first)
        assert ws.receive_json() == {"type": "error", "code": code}
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION


@pytest.mark.parametrize(
    "frame", [b'{"type": "ping"}', "not json", '{"type": "ping"}' + " " * 70_000]
)
def test_malformed_frames_close_the_connection(client: TestClient, frame: str | bytes) -> None:
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        if isinstance(frame, bytes):
            ws.send_bytes(frame)
        else:
            ws.send_text(frame)
        assert ws.receive_json() == {"type": "error", "code": "malformed_message"}
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION


def test_a_silent_daemon_is_dropped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protocol, "HELLO_TIMEOUT_SECONDS", 0.2)
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION


def test_a_message_flood_closes_the_connection(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon_link, "MAX_MESSAGES_PER_MINUTE", 2)
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        for _ in range(2):
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "error", "code": "unexpected_message"}


def test_a_revocation_ends_the_connection_at_the_next_heartbeat(
    client: TestClient, engine: Engine
) -> None:
    """Defense in depth: each heartbeat checks the token again."""
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        # Revoked behind the server's back: no live connection is closed.
        with Session(engine) as db, db.begin():
            db.execute(
                update(Daemon).where(Daemon.id == daemon["id"]).values(revoked_at=Daemon.created_at)
            )
        ws.send_json({"type": "ping"})
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION


def test_a_revocation_closes_the_live_connection(client: TestClient) -> None:
    csrf, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        assert client.post(f"/api/daemons/{daemon['id']}/revoke", headers=csrf).status_code == 204
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION


def test_a_new_connection_replaces_the_previous_one(client: TestClient) -> None:
    _, daemon = _daemon(client)
    live: LiveConnections = client.app.state.live_connections  # type: ignore[attr-defined]

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as first:
        first.send_json(HELLO)
        first.receive_json()
        with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as second:
            second.send_json(HELLO)
            assert second.receive_json()["type"] == "welcome"
            assert _closed(first) == protocol.CLOSE_POLICY_VIOLATION
            assert live.count(uuid.UUID(daemon["id"])) == 1


def test_a_revocation_between_the_checks_is_not_missed(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token is checked again once the connection is registered."""
    _, daemon = _daemon(client)
    check = daemon_link._check_token
    calls = 0

    def revoked_after_first_check(factory: Any, token: str) -> uuid.UUID | None:
        nonlocal calls
        calls += 1
        result = check(factory, token)
        if calls == 1:
            # A revocation that commits before the connection is registered, so it
            # finds no live connection to close.
            with Session(engine) as db, db.begin():
                db.execute(
                    update(Daemon)
                    .where(Daemon.id == daemon["id"])
                    .values(revoked_at=Daemon.created_at)
                )
        return result

    monkeypatch.setattr(daemon_link, "_check_token", revoked_after_first_check)

    with pytest.raises(WebSocketDisconnect) as closed:
        client.websocket_connect(PATH, headers=_auth(daemon["token"])).__enter__()
    assert closed.value.code == protocol.CLOSE_POLICY_VIOLATION
    assert calls == 2
    live: LiveConnections = client.app.state.live_connections  # type: ignore[attr-defined]
    assert live.count(uuid.UUID(daemon["id"])) == 0


def test_local_policy_reports_are_audited_for_the_operator(
    client: TestClient, engine: Engine
) -> None:
    _, daemon = _daemon(client)
    task = str(uuid.uuid4())

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        ws.send_json(
            {"type": "report", "event": "task_abandoned", "reason": "stopped", "task_id": task}
        )
        ws.send_json({"type": "report", "event": "emergency_stop"})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    with Session(engine) as db:
        events = db.execute(
            select(AuditEvent.action, AuditEvent.actor_type, AuditEvent.target, AuditEvent.details)
            .where(AuditEvent.action.like("daemon.%"))
            .order_by(AuditEvent.id)
        ).all()
    target = f"daemon:{daemon['id']}"
    assert [tuple(event) for event in events][-2:] == [
        ("daemon.task_abandoned", "operator", target, {"reason": "stopped", "task_id": task}),
        ("daemon.emergency_stop", "operator", target, {}),
    ]


@pytest.mark.parametrize(
    "report",
    [
        {"type": "report", "event": "agent_promoted"},
        {"type": "report", "event": "paused", "reason": "free text from the daemon"},
        {"type": "report", "event": "tool_refused", "tool": "rm -rf /"},
    ],
)
def test_invalid_reports_close_the_connection(
    client: TestClient, report: dict[str, object]
) -> None:
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        ws.send_json(report)
        assert ws.receive_json() == {"type": "error", "code": "malformed_message"}


def test_a_report_flood_closes_the_connection(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon_link, "MAX_REPORTS_PER_MINUTE", 2)
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        for _ in range(3):
            ws.send_json({"type": "report", "event": "paused"})
        assert ws.receive_json() == {"type": "error", "code": "unexpected_message"}


def test_reports_check_the_token_again(client: TestClient, engine: Engine) -> None:
    """A daemon that sends only reports cannot outlive its revocation."""
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        with Session(engine) as db, db.begin():
            db.execute(
                update(Daemon).where(Daemon.id == daemon["id"]).values(revoked_at=Daemon.created_at)
            )
        ws.send_json({"type": "report", "event": "paused"})
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION

    with Session(engine) as db:
        assert not db.scalar(select(AuditEvent.id).where(AuditEvent.action == "daemon.paused"))


def test_reports_do_not_replace_the_heartbeat(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protocol, "HEARTBEAT_TIMEOUT_SECONDS", 0.2)
    _, daemon = _daemon(client)

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        time.sleep(0.15)
        ws.send_json({"type": "report", "event": "paused"})
        time.sleep(0.15)
        ws.send_json({"type": "report", "event": "resumed"})
        assert _closed(ws) == protocol.CLOSE_POLICY_VIOLATION


def test_task_offers_go_out_before_the_next_pong(client: TestClient) -> None:
    _, daemon = _daemon(client)
    live: LiveConnections = client.app.state.live_connections  # type: ignore[attr-defined]
    offer = protocol.TaskOffer(
        task_id=uuid.uuid4(),
        agent_name="worker-1",
        agent_email="w@agents.example",
        title="Fix the login form",
        description="",
    )

    with client.websocket_connect(PATH, headers=_auth(daemon["token"])) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        assert live.offer(uuid.UUID(daemon["id"]), offer) is True
        ws.send_json({"type": "ping"})
        first = ws.receive_text()
        second = ws.receive_json()

    assert protocol.parse_server_message(first) == offer
    assert second == {"type": "pong"}
