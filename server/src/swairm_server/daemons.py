"""Daemon registration, token authentication and revocation (docs/operators/daemons.md).

An operator registers a daemon and gets its token once. The server keeps only the
token's SHA-256. Revoking a daemon is final: the database refuses to clear
``revoked_at``. It also closes the daemon's live connections, which the
connection layer registers in ``LiveConnections``.
"""

import hmac
import logging
import secrets
import threading
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated

import anyio.from_thread
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from swairm_server.audit import lock_chain, record_event
from swairm_server.auth import Db, Signed, token_hash
from swairm_server.db.models import Daemon
from swairm_server.direction import daemon_revoked
from swairm_shared.protocol import TaskOffer

# 256 random bits; the prefix makes a leaked token recognizable by secret scanners.
TOKEN_PREFIX = "swd_"  # noqa: S105 (a public prefix, not a secret)
TOKEN_BYTES = 32
MAX_TOKEN_LENGTH = 128
MAX_DAEMON_NAME_LENGTH = 100
LAST_SEEN_RESOLUTION = timedelta(minutes=1)
# Offers waiting for a daemon's next heartbeat; more are refused, never queued.
MAX_PENDING_OFFERS = 32

Closer = Callable[[], Awaitable[None]]
_log = logging.getLogger(__name__)


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


class LiveConnections:
    """Live daemon connections, so that a revocation can close them at once, and the
    task offers waiting to go out on them."""

    def __init__(self) -> None:
        self._closers: dict[uuid.UUID, dict[int, Closer]] = {}
        self._offers: dict[uuid.UUID, deque[TaskOffer]] = {}
        self._lock = threading.Lock()
        self._next = 0

    def register(self, daemon_id: uuid.UUID, close: Closer) -> Callable[[], None]:
        """Record a connection's close function; returns the function that forgets it."""
        with self._lock:
            self._next += 1
            handle = self._next
            self._closers.setdefault(daemon_id, {})[handle] = close

        def forget() -> None:
            with self._lock:
                closers = self._closers.get(daemon_id, {})
                closers.pop(handle, None)
                if not closers:
                    self._closers.pop(daemon_id, None)
                    self._offers.pop(daemon_id, None)

        return forget

    def offer(self, daemon_id: uuid.UUID, offer: TaskOffer) -> bool:
        """Queue a task offer for the daemon's next heartbeat.

        Returns False, and queues nothing, when the daemon is not connected or has
        ``MAX_PENDING_OFFERS`` waiting: the caller offers the task again later.
        """
        with self._lock:
            if daemon_id not in self._closers:
                return False
            pending = self._offers.setdefault(daemon_id, deque())
            if len(pending) >= MAX_PENDING_OFFERS:
                return False
            pending.append(offer)
            return True

    def take_offers(self, daemon_id: uuid.UUID) -> list[TaskOffer]:
        """The daemon's waiting offers, oldest first; they leave the queue."""
        with self._lock:
            pending = self._offers.pop(daemon_id, None)
        return list(pending or ())

    def count(self, daemon_id: uuid.UUID) -> int:
        with self._lock:
            return len(self._closers.get(daemon_id, {}))

    async def close_others(self, daemon_id: uuid.UUID, keep: Closer) -> None:
        """Close the daemon's connections other than ``keep``, and forget them."""
        with self._lock:
            closers = self._closers.get(daemon_id, {})
            others = [handle for handle, close in closers.items() if close is not keep]
            to_close = [closers.pop(handle) for handle in others]
        await _close_each(daemon_id, to_close)

    async def close_all(self, daemon_id: uuid.UUID) -> None:
        with self._lock:
            closers = list(self._closers.pop(daemon_id, {}).values())
            self._offers.pop(daemon_id, None)
        await _close_each(daemon_id, closers)


async def _close_each(daemon_id: uuid.UUID, closers: list[Closer]) -> None:
    for close in closers:
        try:
            await close()
        except Exception:
            # One failing connection must not keep the others open.
            _log.exception("Closing a connection of daemon %s failed", daemon_id)


def authenticate_daemon(db: Session, token: str) -> Daemon | None:
    """The daemon a token belongs to, if it is not revoked; None otherwise.

    The lookup goes through the token's hash; the stored hash is then compared in
    constant time. A successful authentication updates ``last_seen_at``.
    """
    if not token.startswith(TOKEN_PREFIX) or len(token) > MAX_TOKEN_LENGTH:
        return None
    digest = token_hash(token)
    daemon = db.scalar(select(Daemon).where(Daemon.token_hash == digest))
    if daemon is None or daemon.revoked_at is not None:
        return None
    if not hmac.compare_digest(daemon.token_hash, digest):
        return None
    now = datetime.now(UTC)
    if daemon.last_seen_at is None or now - daemon.last_seen_at >= LAST_SEEN_RESOLUTION:
        daemon.last_seen_at = now
    return daemon


# --- Routes ------------------------------------------------------------------------


class NewDaemon(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=MAX_DAEMON_NAME_LENGTH)]


class DaemonInfo(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    last_seen_at: datetime | None
    revoked_at: datetime | None
    # What the daemon last said of its agents, and what the operator asked for on the
    # server (docs/operators/operator-controls.md).
    reported: str
    hold: str
    max_concurrent_tasks: int | None
    max_task_minutes: int | None


class RegisteredDaemon(DaemonInfo):
    token: str


def daemon_info(daemon: Daemon) -> DaemonInfo:
    return DaemonInfo(
        id=daemon.id,
        name=daemon.name,
        created_at=daemon.created_at,
        last_seen_at=daemon.last_seen_at,
        revoked_at=daemon.revoked_at,
        reported=daemon.reported,
        hold=daemon.hold,
        max_concurrent_tasks=daemon.max_concurrent_tasks,
        max_task_minutes=daemon.max_task_minutes,
    )


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/daemons")

    @router.post("", status_code=201)
    def register(body: NewDaemon, current: Signed, db: Db) -> RegisteredDaemon:
        """Register a daemon; the token is in this answer only, never stored or shown again."""
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="Invalid daemon name.")
        token = new_token()
        daemon = Daemon(
            operator_id=current.operator_id,
            operator_name=current.operator_name,
            name=name,
            token_hash=token_hash(token),
        )
        db.add(daemon)
        db.flush()
        db.refresh(daemon)
        record_event(
            db,
            actor_type="operator",
            actor_id=current.operator_id,
            actor_name=current.operator_name,
            action="daemon.registered",
            target=f"daemon:{daemon.id}",
            details={"name": name},
        )
        return RegisteredDaemon(**daemon_info(daemon).model_dump(), token=token)

    @router.get("")
    def list_daemons(current: Signed, db: Db) -> list[DaemonInfo]:
        """The signed-in operator's own daemons, without their tokens."""
        daemons = db.scalars(
            select(Daemon)
            .where(Daemon.operator_id == current.operator_id)
            .order_by(Daemon.created_at)
        )
        return [daemon_info(daemon) for daemon in daemons]

    @router.post("/{daemon_id}/revoke", status_code=204)
    def revoke(daemon_id: uuid.UUID, request: Request, current: Signed) -> None:
        """Revoke one of the operator's daemons, then close its live connections.

        The revocation is committed in its own transaction before any connection is
        closed, so a reconnection already finds the token revoked. The agents' tasks
        and requests are settled last: trouble there cannot undo the revocation, and
        the same request may be sent again. Another operator's daemon answers 404, as
        an unknown one does.
        """
        factory: sessionmaker[Session] = request.app.state.sessions
        with factory() as db, db.begin():
            # Before the daemon's row, as everywhere else: no deadlock with its reports.
            lock_chain(db)
            daemon = db.scalar(
                select(Daemon)
                .where(Daemon.id == daemon_id, Daemon.operator_id == current.operator_id)
                .with_for_update()
            )
            if daemon is None:
                raise HTTPException(status_code=404, detail="Not Found")
            if daemon.revoked_at is None:
                daemon.revoked_at = datetime.now(UTC)
                record_event(
                    db,
                    actor_type="operator",
                    actor_id=current.operator_id,
                    actor_name=current.operator_name,
                    action="daemon.revoked",
                    target=f"daemon:{daemon.id}",
                )
        live: LiveConnections = request.app.state.live_connections
        # Sync routes run in a worker thread: close on the event loop and wait.
        anyio.from_thread.run(live.close_all, daemon_id)
        with factory() as db, db.begin():
            lock_chain(db)
            daemon_revoked(db, daemon_id)

    return router
