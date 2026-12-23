"""The daemons' WebSocket endpoint: authentication, heartbeat and connection tracking.

A daemon connects out to ``/api/daemon/connect`` with its token in an
``Authorization: Bearer`` header. The server refuses, before accepting the
connection, any request that carries an ``Origin`` header (browsers always send
one, answered 403), exceeds the rate limit (429), or presents an unknown or revoked
token (401). It then
registers the connection, so that a revocation can close it, and checks the token
again, so that a revocation committed in between is not missed (docs/operators/daemons.md).

Every frame is validated against ``swairm_shared.protocol``; anything else closes
the connection. At each heartbeat the server assigns ready tasks to the daemon's idle
workers and offers them; the daemon's ``task_accepted`` and ``task_refused`` reports
answer those offers. The operator's local commands change their agents' presence, and a
withdrawal or a stop gives their tasks back (docs/coordination/direction.md).
"""

import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Final

import anyio
import anyio.to_thread
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, sessionmaker

from swairm_server.audit import lock_chain, record_event
from swairm_server.auth import Limiters, client_key
from swairm_server.daemons import MAX_TOKEN_LENGTH, LiveConnections, authenticate_daemon
from swairm_server.db.models import Daemon
from swairm_server.direction import daemon_commanded, daemon_connected, heartbeat
from swairm_server.events import due_wakes
from swairm_server.task_lifecycle import (
    OfferBook,
    assign_for_daemon,
    daemon_answered,
    expire_offers,
    release_overdue,
)
from swairm_shared import protocol
from swairm_shared.protocol import CLOSE_POLICY_VIOLATION, ErrorCode, Hello, Ping, Report

PATH: Final = "/api/daemon/connect"
# RFC 6455 close code registered for "try again later".
CLOSE_TRY_AGAIN_LATER: Final = 1013
# A daemon sends one ping per heartbeat: far more than that is abuse.
MAX_MESSAGES_PER_MINUTE: Final = 60
# Each report adds a row to the append-only audit log: a tighter limit.
MAX_REPORTS_PER_MINUTE: Final = 20


def _bearer(websocket: WebSocket) -> str | None:
    header = websocket.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > MAX_TOKEN_LENGTH:
        return None
    return token


def _check_token(factory: sessionmaker[Session], token: str) -> uuid.UUID | None:
    """The daemon's id if its token is valid and not revoked, in its own transaction."""
    with factory() as db, db.begin():
        daemon = authenticate_daemon(db, token)
        return daemon.id if daemon is not None else None


def _lock_live(db: Session, daemon_id: uuid.UUID) -> Daemon | None:
    """The daemon once the audit chain's lock is held; None if it was revoked meanwhile."""
    lock_chain(db)
    daemon = db.get(Daemon, daemon_id, populate_existing=True)
    return None if daemon is None or daemon.revoked_at is not None else daemon


def _record_report(
    factory: sessionmaker[Session], daemon_id: uuid.UUID, report: Report, book: OfferBook
) -> None:
    """Audit a local policy report, on behalf of the daemon's operator; an answer to an
    offer also moves the offered task, if it is one of this daemon's."""
    with factory() as db, db.begin():
        if (daemon := _lock_live(db, daemon_id)) is None:
            return
        details = {
            key: str(value)
            for key, value in (
                ("reason", report.reason),
                ("task_id", report.task_id),
                ("tool", report.tool),
            )
            if value is not None
        }
        record_event(
            db,
            actor_type="operator",
            actor_id=daemon.operator_id,
            actor_name=daemon.operator_name,
            action=f"daemon.{report.event}",
            target=f"daemon:{daemon_id}",
            details=details,
        )
        if report.event in ("task_accepted", "task_refused") and report.task_id is not None:
            daemon_answered(db, daemon_id, report.task_id, report.event == "task_accepted", book)
        daemon_commanded(db, daemon_id, report.event, book)


def _record_hello(
    factory: sessionmaker[Session], daemon_id: uuid.UUID, hello: Hello, book: OfferBook
) -> None:
    with factory() as db, db.begin():
        if _lock_live(db, daemon_id) is not None:
            daemon_connected(db, daemon_id, hello.status, book)


def _turn(
    factory: sessionmaker[Session], daemon_id: uuid.UUID, book: OfferBook
) -> list[protocol.TaskOffer | protocol.Wake]:
    """See who is there and who directs, take back unanswered offers and overdue tasks,
    then assign and offer ready tasks to the daemon, and signal the wakes due; once per
    heartbeat interval, however often it pings."""
    if not book.due(daemon_id):
        return []
    with factory() as db, db.begin():
        # The audit chain first, then task rows (lock_chain). This also serializes
        # assignment, so two connections cannot both see a worker idle.
        if _lock_live(db, daemon_id) is None:
            return []
        heartbeat(db, daemon_id)
        expire_offers(db)
        release_overdue(db)
        return [*assign_for_daemon(db, daemon_id, book), *due_wakes(db, daemon_id)]


class _Refused(Exception):
    def __init__(self, code: ErrorCode | None) -> None:
        self.code = code


def build_router() -> APIRouter:
    router = APIRouter()

    @router.websocket(PATH)
    async def connect(websocket: WebSocket) -> None:
        state = websocket.app.state
        limiters: Limiters = state.limiters
        client = client_key(websocket.client.host if websocket.client else "unknown")
        if "origin" in websocket.headers:
            await _deny(websocket, 403, "Browsers may not connect here.")
            return
        # Only refused tokens count as authentication attempts: valid daemons that
        # reconnect never use up the attempts that operators' logins share.
        if not limiters.requests.hit(client) or limiters.auth_attempts.blocked(client):
            await _deny(websocket, 429, "Too many requests. Try again later.")
            return
        token = _bearer(websocket)
        factory: sessionmaker[Session] = state.sessions
        daemon_id = None
        if token is not None:
            daemon_id = await anyio.to_thread.run_sync(_check_token, factory, token)
        if token is None or daemon_id is None:
            limiters.auth_attempts.hit(client)
            await _deny(websocket, 401, "Unknown or revoked daemon token.")
            return

        live: LiveConnections = state.live_connections
        book: OfferBook = state.offer_book

        async def close() -> None:
            await _close(websocket)

        forget = live.register(daemon_id, close)
        try:
            # One connection per daemon: the newest replaces the others. Registered
            # first, so that of two simultaneous connections none outlives the other.
            await live.close_others(daemon_id, close)
            # Checked again once registered: a revocation committed since the first
            # check either sees this connection and closes it, or is seen here.
            if await anyio.to_thread.run_sync(_check_token, factory, token) != daemon_id:
                await _close(websocket)
                return
            await websocket.accept()
            await _serve(
                websocket,
                daemon_id,
                lambda: _check_token(factory, token),
                lambda report: _record_report(factory, daemon_id, report, book),
                lambda: [*live.take_offers(daemon_id), *_turn(factory, daemon_id, book)],
                lambda hello: _record_hello(factory, daemon_id, hello, book),
            )
        finally:
            forget()

    return router


async def _receive(websocket: WebSocket, timeout: float) -> Hello | Ping | Report:
    with anyio.fail_after(timeout):
        frame = await websocket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame.get("code", 1000))
    text, data = frame.get("text"), frame.get("bytes")
    try:
        return protocol.parse_daemon_message(text if text is not None else (data or b""))
    except protocol.ProtocolError:
        raise _Refused("malformed_message") from None


async def _serve(
    websocket: WebSocket,
    daemon_id: uuid.UUID,
    still_valid: Callable[[], uuid.UUID | None],
    record: Callable[[Report], None],
    take_turn: Callable[[], Sequence[protocol.TaskOffer | protocol.Wake]] = tuple,
    greet: Callable[[Hello], None] = lambda hello: None,
) -> None:
    try:
        try:
            hello = await _receive(websocket, protocol.HELLO_TIMEOUT_SECONDS)
        except TimeoutError:
            raise _Refused(None) from None
        if not isinstance(hello, Hello):
            raise _Refused("unexpected_message")
        if hello.protocol != protocol.PROTOCOL_VERSION:
            raise _Refused("unsupported_protocol")
        await anyio.to_thread.run_sync(greet, hello)
        await websocket.send_text(
            protocol.encode(
                protocol.Welcome(
                    protocol=protocol.PROTOCOL_VERSION,
                    daemon_id=daemon_id,
                    heartbeat_seconds=protocol.HEARTBEAT_SECONDS,
                )
            )
        )
        window_start, count, reports = time.monotonic(), 0, 0
        last_ping = window_start
        while True:
            try:
                message = await _receive(websocket, protocol.HEARTBEAT_TIMEOUT_SECONDS)
            except TimeoutError:
                raise _Refused(None) from None
            now = time.monotonic()
            if now - window_start >= 60:
                window_start, count, reports = now, 0, 0
            count += 1
            if count > MAX_MESSAGES_PER_MINUTE or isinstance(message, Hello):
                raise _Refused("unexpected_message")
            # Reports do not replace the heartbeat, which checks the token again.
            if now - last_ping > protocol.HEARTBEAT_TIMEOUT_SECONDS:
                raise _Refused(None)
            # Every message, report or ping, checks the token again first.
            if await anyio.to_thread.run_sync(still_valid) != daemon_id:
                raise _Refused(None)
            if isinstance(message, Report):
                reports += 1
                if reports > MAX_REPORTS_PER_MINUTE:
                    raise _Refused("unexpected_message")
                # Recorded; an answer to an offer moves only that daemon's offered task.
                await anyio.to_thread.run_sync(record, message)
                continue
            last_ping = now
            # Task offers and wakes go out just before the pong: the daemon reads them
            # while it waits for it, so each side only ever sends in turn.
            for message_out in await anyio.to_thread.run_sync(take_turn):
                await websocket.send_text(protocol.encode(message_out))
            await websocket.send_text(protocol.encode(protocol.Pong()))
    except WebSocketDisconnect:
        return
    except _Refused as refused:
        if refused.code is not None:
            # The connection may be closed already, by a revocation for example.
            with suppress(RuntimeError, WebSocketDisconnect):
                await websocket.send_text(protocol.encode(protocol.Error(code=refused.code)))
        await _close(websocket)


async def _deny(websocket: WebSocket, status: int, detail: str) -> None:
    """Refuse the handshake with an HTTP status, so that the daemon knows whether to retry."""
    if "websocket.http.response" in websocket.scope.get("extensions", {}):
        headers = {"Retry-After": "60"} if status == 429 else None
        await websocket.send_denial_response(
            JSONResponse({"detail": detail}, status_code=status, headers=headers)
        )
    elif status == 429:
        # Without the extension, a refusal before accepting is always a 403, which
        # stops the daemon: accept, then close with "try again later" instead.
        await websocket.accept()
        await websocket.close(code=CLOSE_TRY_AGAIN_LATER)
    else:
        # Closing before accepting answers the handshake with 403.
        await websocket.close(code=CLOSE_POLICY_VIOLATION)


async def _close(websocket: WebSocket) -> None:
    """Close the connection, if it is not closed already."""
    with suppress(RuntimeError, WebSocketDisconnect):
        await websocket.close(code=CLOSE_POLICY_VIOLATION)
