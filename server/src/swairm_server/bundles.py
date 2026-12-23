"""Git bundles between the server and the daemons, over HTTPS (docs/internals/daemon-protocol.md).

Bundles are too large for the daemon's WebSocket (64 KiB frames), so they travel
over two routes, authenticated by the daemon token like the WebSocket:

- ``GET  /api/daemon/tasks/{task_id}/base``: the base bundle a task workspace starts
  from (ADR 0003), written by the forge connector (``connector``). Without a connected
  repository the server answers 404.
- ``PUT  /api/daemon/tasks/{task_id}/work``: the agent's work on the task branch,
  sent regularly as work in progress and once on submission (``?final=true``). The
  server keeps the latest bundle per task for the forge connector, which checks it
  fully before pushing (ADR 0003), and audits each one.

A daemon reaches only the tasks assigned to one of its agents, while they are in
progress. Once the final work arrived, only that same work, sent again after a lost
answer, is acknowledged: nothing changes. Uploads are capped in size and rate; browsers are refused.
"""

import hashlib
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Final

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from swairm_server import body_limits, deliveries
from swairm_server.audit import lock_chain, record_event
from swairm_server.auth import Limiters, client_key
from swairm_server.daemons import MAX_TOKEN_LENGTH, authenticate_daemon
from swairm_server.db.models import Agent, Membership, ProjectAgent, Task
from swairm_server.projects import RIGHTS
from swairm_server.ratelimit import SlidingWindowLimiter
from swairm_server.task_lifecycle import WORK_RIGHT, Actor, submitted, transition
from swairm_shared.protocol import BUNDLE_MEDIA_TYPE, MAX_BUNDLE_BYTES, TASK_REF

BASE_PATH: Final = "/api/daemon/tasks/{task_id}/base"
WORK_PATH: Final = "/api/daemon/tasks/{task_id}/work"
# A daemon sends work in progress every few minutes per task: far more is abuse.
TRANSFERS_PER_MINUTE: Final = 12
# Uploads open at once: one per task, two per daemon, four per operator, each finished within a
# deadline, so that stalled uploads cannot pile up partial files on the disk.
MAX_UPLOADS_PER_DAEMON: Final = 2
# All their daemons together: nobody uses up the instance's places.
MAX_UPLOADS_PER_OPERATOR: Final = 4
MAX_UPLOADS: Final = 16
# Kept free on the bundles' disk, beyond every upload in progress.
MIN_FREE_BYTES: Final = 1024 * 1024 * 1024
UPLOAD_SECONDS: Final = 300
ACTIVE_STATUSES: Final = ("assigned", "in_progress")
# Every Git bundle starts with one of these signatures (gitformat-bundle(5)).
_SIGNATURES: Final = (b"# v2 git bundle\n", b"# v3 git bundle\n")
# The header lists references and prerequisites, one line each: far less than this.
MAX_HEADER_BYTES: Final = 64 * 1024
_TASK_HEAD: Final = re.compile(rb"([0-9a-f]{40}(?:[0-9a-f]{24})?) " + TASK_REF.encode())
_CHUNK: Final = 64 * 1024


@dataclass(frozen=True)
class BundleStore:
    """Where the server keeps bundles: a directory only the server can read."""

    root: Path

    def base(self, project_id: uuid.UUID) -> Path:
        return self.root / "base" / f"{project_id}.bundle"

    def work(self, task_id: uuid.UUID) -> Path:
        return self.root / "work" / f"{task_id}.bundle"

    def prepare(self) -> None:
        for directory in (self.root, self.root / "base", self.root / "work"):
            directory.mkdir(mode=0o700, exist_ok=True)

    @classmethod
    def from_env(cls) -> BundleStore | None:
        directory = os.environ.get("SWAIRM_BUNDLE_DIR")
        return cls(Path(directory)) if directory else None


@dataclass(frozen=True)
class Assignment:
    operator_id: uuid.UUID
    daemon_id: uuid.UUID
    task_id: uuid.UUID
    project_id: uuid.UUID
    agent_id: uuid.UUID
    agent_name: str
    # The final work arrived already: the task waits for its review.
    submitted: bool = field(default=False, compare=False)


def _assignment(
    db: Session, token: str, task_id: uuid.UUID, lock: bool = False, submitted: bool = False
) -> Assignment | None:
    """The task, if the token's daemon runs the agent it is assigned to, in progress,
    and the agent's operator still has the right to work on the project's tasks;
    with ``submitted``, also once its work was submitted;
    with ``lock``, the task row stays locked until the end of the transaction."""
    daemon = authenticate_daemon(db, token)
    if daemon is None:
        return None
    query = (
        select(Task.project_id, Agent.id, Agent.name, Task.status)
        .join(ProjectAgent, ProjectAgent.id == Task.assignee_id)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .join(
            Membership,
            (Membership.project_id == Task.project_id)
            & (Membership.operator_id == Agent.operator_id),
        )
        .where(
            Task.id == task_id,
            Task.status.in_((*ACTIVE_STATUSES, "in_review") if submitted else ACTIVE_STATUSES),
            Agent.daemon_id == daemon.id,
            # An agent never has more rights than its operator.
            Membership.role.in_(sorted(RIGHTS[WORK_RIGHT])),
        )
    )
    if lock:
        query = query.with_for_update(of=Task)
    row = db.execute(query).one_or_none()
    if row is None:
        return None
    return Assignment(
        daemon.operator_id, daemon.id, task_id, row[0], row[1], row[2], row[3] == "in_review"
    )


def _submitted(db: Session, assignment: Assignment, commit: str) -> None:
    """The final work moves the task to review; accepted first if the daemon's
    acceptance has not arrived yet."""
    task = db.get_one(Task, assignment.task_id, with_for_update=True)
    actor = Actor("agent", assignment.agent_id, assignment.agent_name)
    if task.status == "assigned":
        transition(db, task, "in_progress", actor, "accepted")
    task.deliverable_ref = commit
    submitted(db, task, actor, ready=deliveries.repository_of(db, task.project_id) is None)


_log = logging.getLogger(__name__)
RETRY_LATER: Final = {"Retry-After": "60"}


def _check_space(directory: Path) -> None:
    """Refuse an upload the disk may not hold with the others in progress."""
    if shutil.disk_usage(directory).free < MIN_FREE_BYTES + MAX_UPLOADS * MAX_BUNDLE_BYTES:
        _log.error("The disk of the bundles is almost full: uploads are refused.")
        raise HTTPException(503, "The server is short of space. Try again later.", RETRY_LATER)


class UploadSlots:
    """The uploads in progress: one per task, ``MAX_UPLOADS_PER_DAEMON`` per daemon,
    ``MAX_UPLOADS_PER_OPERATOR`` for all the daemons of an operator and ``MAX_UPLOADS`` in
    all."""

    def __init__(self) -> None:
        # By operator and daemon.
        self._tasks: dict[tuple[uuid.UUID, uuid.UUID], set[uuid.UUID]] = {}
        self._lock = threading.Lock()

    def acquire(self, operator_id: uuid.UUID, daemon_id: uuid.UUID, task_id: uuid.UUID) -> None:
        with self._lock:
            tasks = self._tasks.get((operator_id, daemon_id), set())
            theirs = sum(len(held) for (who, _), held in self._tasks.items() if who == operator_id)
            if task_id in tasks:
                raise HTTPException(409, "An upload for this task is already in progress.")
            if len(tasks) >= MAX_UPLOADS_PER_DAEMON or theirs >= MAX_UPLOADS_PER_OPERATOR:
                raise HTTPException(
                    429, "Too many uploads in progress. Try again later.", {"Retry-After": "60"}
                )
            if sum(len(uploads) for uploads in self._tasks.values()) >= MAX_UPLOADS:
                raise HTTPException(503, "The server is busy. Try again later.", RETRY_LATER)
            self._tasks[operator_id, daemon_id] = {*tasks, task_id}

    def release(self, operator_id: uuid.UUID, daemon_id: uuid.UUID, task_id: uuid.UUID) -> None:
        with self._lock:
            tasks = self._tasks.get((operator_id, daemon_id), set())
            tasks.discard(task_id)
            if not tasks:
                self._tasks.pop((operator_id, daemon_id), None)


def build_router(store: BundleStore | None, limiters: Limiters) -> APIRouter:
    router = APIRouter()
    per_daemon = SlidingWindowLimiter(TRANSFERS_PER_MINUTE, 60)
    slots = UploadSlots()

    def storage() -> BundleStore:
        if store is None:
            raise HTTPException(503, "Bundle storage is not configured on this server.")
        return store

    def lookup(request: Request, task_id: uuid.UUID) -> Assignment:
        storage()
        if "origin" in request.headers:
            raise HTTPException(403, "Browsers may not use this route.")
        client = client_key(request.client.host if request.client else "unknown")
        if limiters.auth_attempts.blocked(client):
            raise HTTPException(429, "Too many requests. Try again later.", {"Retry-After": "60"})
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        assignment = None
        if scheme.lower() == "bearer" and token and len(token) <= MAX_TOKEN_LENGTH:
            factory: sessionmaker[Session] = request.app.state.sessions
            with factory() as db, db.begin():
                # Work may be sent again after a lost answer (``_keep``).
                assignment = _assignment(db, token, task_id, submitted=request.method == "PUT")
        if assignment is None:
            # Unknown token, revoked daemon or someone else's task: one answer, so
            # that a daemon cannot learn which tasks exist.
            limiters.auth_attempts.hit(client)
            raise HTTPException(404, "No such task for this daemon.")
        if not per_daemon.hit(str(assignment.daemon_id)):
            raise HTTPException(429, "Too many transfers. Try again later.", {"Retry-After": "60"})
        return assignment

    async def assigned(request: Request, task_id: uuid.UUID) -> Assignment:
        return await anyio.to_thread.run_sync(lookup, request, task_id)

    Assigned = Annotated[Assignment, Depends(assigned)]

    @router.get(BASE_PATH)
    def base(assignment: Assigned) -> FileResponse:
        path = storage().base(assignment.project_id)
        if not path.is_file():
            raise HTTPException(404, "No base bundle for this project yet.")
        return FileResponse(path, media_type=BUNDLE_MEDIA_TYPE)

    @router.put(WORK_PATH, status_code=204)
    async def work(
        request: Request, assignment: Assigned, final: Annotated[bool, Query()] = False
    ) -> Response:
        if request.headers.get("content-type") != BUNDLE_MEDIA_TYPE:
            raise HTTPException(415, f"Send a Git bundle as {BUNDLE_MEDIA_TYPE}.")
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            raise HTTPException(411, "Content-Length is required.")
        if int(length) > MAX_BUNDLE_BYTES:
            raise HTTPException(413, "The bundle is too large.")
        target = storage().work(assignment.task_id)
        part = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
        place = assignment.operator_id, assignment.daemon_id, assignment.task_id
        slots.acquire(*place)
        try:
            _check_space(target.parent)
            # The upload has its own deadline and size, below.
            body_limits.own_limits(request.scope, UPLOAD_SECONDS + 10)
            try:
                with anyio.fail_after(UPLOAD_SECONDS):
                    size, digest = await _receive(request, part, int(length))
            except TimeoutError:
                raise HTTPException(408, "The upload took too long.") from None
            factory: sessionmaker[Session] = request.app.state.sessions
            _, _, token = request.headers.get("authorization", "").partition(" ")
            await anyio.to_thread.run_sync(
                _keep, factory, token, assignment, (part, target), (final, size, digest)
            )
        finally:
            part.unlink(missing_ok=True)
            slots.release(*place)
        return Response(status_code=204)

    return router


async def _receive(request: Request, part: Path, length: int) -> tuple[int, str]:
    """Stream the body into ``part``, within the announced length; check its signature."""
    digest = hashlib.sha256()
    size = 0
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        async for chunk in request.stream():
            size += len(chunk)
            if size > length:
                raise HTTPException(400, "The body is longer than its Content-Length.")
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    if size != length:
        raise HTTPException(400, "The body is shorter than its Content-Length.")
    with part.open("rb") as written:
        if written.read(len(_SIGNATURES[0])) not in _SIGNATURES:
            raise HTTPException(422, "Not a Git bundle.")
    return size, digest.hexdigest()


def bundle_commit(path: Path) -> str | None:
    """The commit a bundle's header says the task's branch is at; None unless the bundle
    carries that branch and no other reference.

    What a human approves is named by it. It is the daemon's claim until the bundle is
    unpacked, which only the forge connector does."""
    with path.open("rb") as bundle:
        header, end, _ = bundle.read(MAX_HEADER_BYTES).partition(b"\n\n")
    lines = header.split(b"\n")
    if not end or lines[0] + b"\n" not in _SIGNATURES:
        return None
    # "@" lines are capabilities (v3), "-" lines are prerequisites (gitformat-bundle).
    heads = [line for line in lines[1:] if not line.startswith((b"@", b"-"))]
    match = _TASK_HEAD.fullmatch(heads[0]) if len(heads) == 1 else None
    return match[1].decode() if match else None


def _digest(path: Path, size: int) -> str | None:
    """The SHA-256 of the bundle held at ``path``; None if absent or not of ``size``."""
    try:
        if path.stat().st_size != size:
            return None
        with path.open("rb") as held:
            return hashlib.file_digest(held, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _keep(
    factory: sessionmaker[Session],
    token: str,
    assignment: Assignment,
    paths: tuple[Path, Path],
    received: tuple[bool, int, str],
) -> None:
    """Keep the bundle as the task's latest, and audit it, if the task is still ours."""
    part, target = paths
    final, size, digest = received
    # Hashed before taking the audit chain's lock, which every audited write waits for.
    # Were the task given to another daemon meanwhile, the check below would refuse.
    held = _digest(target, size)
    commit = bundle_commit(part)
    if final and commit is None:
        raise HTTPException(422, "The final bundle must carry the task's branch, and only it.")
    with factory() as db, db.begin():
        # The upload took time: the daemon may have been revoked, or the task
        # reassigned, in the meantime. Checked under the task's lock, taken after
        # the audit chain's (lock_chain), so the task cannot move until commit.
        lock_chain(db)
        current = _assignment(db, token, assignment.task_id, lock=True, submitted=True)
        if current != assignment:
            raise HTTPException(404, "No such task for this daemon.")
        if current.submitted:
            # A retry after a lost answer: a success if it is the work already held,
            # which stays as it is. Anything else comes too late.
            if held == digest:
                return
            raise HTTPException(404, "No such task for this daemon.")
        os.replace(part, target)
        if commit is not None:
            if final:
                _submitted(db, assignment, commit)
            deliveries.received(db, db.get_one(Task, assignment.task_id), commit, final)
        record_event(
            db,
            actor_type="agent",
            actor_id=assignment.agent_id,
            actor_name=assignment.agent_name,
            action="task.work_received",
            target=f"task:{assignment.task_id}",
            details={"final": final, "bytes": size, "sha256": digest},
            project_id=assignment.project_id,
        )
