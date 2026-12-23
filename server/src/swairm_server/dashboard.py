"""The live view of a project, for its members' browsers (docs/coordination/dashboard.md).

A browser opens one WebSocket per project and receives the whole view each time it
changes. The connection only ever carries that view, one way: every action goes through
the API routes, with their CSRF protection. It lasts as long as the operator's session and
their place in the project, which are checked again before each look.
"""

import json
import uuid
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Annotated, Any, Final
from urllib.parse import urlsplit

import anyio
import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, load_only, sessionmaker

from swairm_server.auth import SESSION_COOKIE, Db, Limiters, client_key, peek_session
from swairm_server.db.models import (
    Agent,
    Approval,
    Delivery,
    Membership,
    Message,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_server.direction import interim_candidates
from swairm_server.projects import Permission, ProjectAccess, allowed
from swairm_server.ratelimit import SlidingWindowLimiter

LIVE_PATH: Final = "/api/projects/{project_id}/live"
RIGHT: Final = "project.read"
CLOSED: Final = ("done", "cancelled")

# Provisional technical limits.
LOOK_SECONDS: Final = 2.0
LOOK_TIMEOUT_MS: Final = 3000
SEND_TIMEOUT_SECONDS: Final = 10
MAX_VIEWS_PER_OPERATOR: Final = 10
MAX_VIEWS: Final = 100
# Connections accepted only to say that nobody is signed in, per client address and minute.
SIGNED_OUT_PER_MINUTE: Final = 10
# More than a project's open tasks may number (``MAX_OPEN_TASKS``).
MAX_OPEN_SHOWN: Final = 500
MAX_CLOSED_SHOWN: Final = 50
MAX_AGENTS_SHOWN: Final = 500
MAX_LOGBOOK_SHOWN: Final = 30
MAX_APPROVALS_SHOWN: Final = 50

# Looks at the same time, so that open pages never take all the threads and connections.
MAX_LOOKS: Final = 4
TASK_COLUMNS: Final = (
    Task.parent_task_id,
    Task.title,
    Task.status,
    Task.manager_id,
    Task.assignee_name,
    Task.escalation,
    Task.failure_count,
    Task.requires_human_approval,
    Task.updated_at,
)

APPROVAL_COLUMNS: Final = (
    Approval.kind,
    Approval.requested_by_name,
    Approval.requested_at,
)

# WebSocket close codes: the page signs in again, or tries again later.
CLOSE_SIGNED_OUT: Final = 4401
CLOSE_NOT_A_MEMBER: Final = 4404

CanRead = Annotated[ProjectAccess, Depends(Permission(RIGHT))]


def view(db: Session, project: Project, role: str) -> dict[str, Any]:
    """What the dashboard shows. Names, titles and messages come from agents or operators:
    the page shows them as text only."""
    agents = db.execute(
        select(ProjectAgent, Agent)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .where(ProjectAgent.project_id == project.id)
        .order_by(ProjectAgent.created_at, ProjectAgent.id)
        .limit(MAX_AGENTS_SHOWN)
    ).all()
    # Descriptions are read one task at a time: this runs every few seconds.
    mine = select(Task).options(load_only(*TASK_COLUMNS)).where(Task.project_id == project.id)
    tasks = [
        *db.scalars(
            mine.where(Task.status.not_in(CLOSED))
            .order_by(Task.created_at, Task.id)
            .limit(MAX_OPEN_SHOWN)
        ),
        *db.scalars(
            mine.where(Task.status.in_(CLOSED))
            .order_by(Task.updated_at.desc(), Task.id)
            .limit(MAX_CLOSED_SHOWN)
        ),
    ]
    counts = db.execute(
        select(Task.status, func.count())
        .where(Task.project_id == project.id)
        .group_by(Task.status)
        .order_by(Task.status)
    )
    logbook = db.scalars(
        select(Message)
        .where(Message.project_id == project.id, Message.channel == "logbook")
        .order_by(Message.id.desc())
        .limit(MAX_LOGBOOK_SHOWN)
    )
    pending = db.execute(
        select(Approval, Task.title)
        .options(load_only(*APPROVAL_COLUMNS))
        .outerjoin(Task, Task.id == Approval.task_id)
        .where(Approval.project_id == project.id, Approval.decision == "pending")
        .order_by(Approval.requested_at, Approval.id)
        .limit(MAX_APPROVALS_SHOWN)
    ).all()
    waiting = select(func.count()).where(
        Approval.project_id == project.id, Approval.decision == "pending"
    )
    held = select(func.count()).where(
        Task.project_id == project.id, Task.status == "failed", Task.escalation == "human"
    )
    return {
        "project": {
            "id": str(project.id),
            "name": project.name,
            "objective": project.objective,
            "status": project.status,
            "direction": project.direction,
            "interim_id": str(project.interim_id) if project.interim_id else None,
            "lead_owner_name": project.lead_owner_name,
            # Who could be the interim, while the lead owner has designated nobody.
            "interim_candidates": interim_candidates(db, project),
        },
        "role": role,
        "waiting_approvals": db.scalar(waiting) or 0,
        "approvals": [
            {
                "id": str(approval.id),
                "kind": approval.kind,
                "requested_by_name": approval.requested_by_name,
                "requested_at": approval.requested_at.isoformat(),
                "takeover_at": (
                    (approval.requested_at + project.approval_timeout).isoformat()
                    if approval.kind == "plan"
                    else None
                ),
                "task_title": title,
            }
            for approval, title in pending
        ],
        "held_tasks": db.scalar(held) or 0,
        "task_counts": {status: count for status, count in counts},
        "agents": [
            {
                "id": str(member.id),
                "name": member.agent_name,
                "role": member.agent_role,
                "domain": member.domain,
                "reports_to_id": str(member.reports_to_id) if member.reports_to_id else None,
                "operator_name": agent.operator_name,
                "status": agent.status,
            }
            for member, agent in agents
        ],
        "tasks": [
            {
                "id": str(task.id),
                "parent_id": str(task.parent_task_id) if task.parent_task_id else None,
                "title": task.title,
                "status": task.status,
                "manager_id": str(task.manager_id) if task.manager_id else None,
                "assignee_name": task.assignee_name,
                "escalation": task.escalation,
                "failure_count": task.failure_count,
                "sensitive": task.requires_human_approval,
                "updated_at": task.updated_at.isoformat(),
            }
            for task in tasks
        ],
        "logbook": [
            {
                "id": str(message.id),
                "sender_name": message.sender_name,
                "created_at": message.created_at.isoformat(),
                "written_by_an_agent": message.content,
            }
            for message in logbook
        ],
    }


class TaskDetail(BaseModel):
    id: uuid.UUID
    status: str
    parent_id: uuid.UUID | None
    depends_on: list[uuid.UUID]
    commit: str | None
    # Where the work stands on its way to the forge (docs/hosting/forge.md).
    delivery_status: str | None
    delivery_detail: str | None
    pull_number: int | None
    patch_available: bool
    # Untrusted text: to show as text only.
    title: str
    description: str
    feedback: str | None


# --- The connection ------------------------------------------------------------------


@dataclass
class Views:
    """The open connections, by operator: bounded, in memory (single server worker)."""

    _open: Counter[uuid.UUID] = field(default_factory=Counter)

    def enter(self, operator_id: uuid.UUID) -> bool:
        if self._open.total() >= MAX_VIEWS or self._open[operator_id] >= MAX_VIEWS_PER_OPERATOR:
            return False
        self._open[operator_id] += 1
        return True

    def leave(self, operator_id: uuid.UUID) -> None:
        self._open[operator_id] -= 1
        if self._open[operator_id] <= 0:
            del self._open[operator_id]


def same_origin(origin: str | None, host: str | None) -> bool:
    """Whether the page that opens the connection is this server's own. Browsers send the
    session cookie whatever the page: only the origin tells them apart. Plain HTTP is for a
    local instance only (docs/hosting/tls.md)."""
    if not origin or not host:
        return False
    try:
        page = urlsplit(origin)
    except ValueError:
        return False
    trusted = page.scheme == "https" or (page.scheme == "http" and page.hostname in LOCAL)
    return trusted and page.netloc.lower() == host.lower()


LOCAL: Final = ("localhost", "127.0.0.1", "::1")


class _Gone(Exception):
    def __init__(self, code: int) -> None:
        self.code = code


def _operator(factory: sessionmaker[Session], token: str | None) -> uuid.UUID | None:
    with factory() as db:
        session = peek_session(db, token)
        return session.operator_id if session is not None else None


def _look(factory: sessionmaker[Session], token: str | None, project_id: uuid.UUID) -> str:
    """The view as JSON, if the session and the membership still hold."""
    with factory() as db:
        # A look that waits holds up everyone's: give up, the page tries again.
        db.execute(text(f"SET LOCAL statement_timeout = {LOOK_TIMEOUT_MS}"))
        session = peek_session(db, token)
        if session is None:
            raise _Gone(CLOSE_SIGNED_OUT)
        row = db.execute(
            select(Project, Membership.role)
            .join(Membership, Membership.project_id == Project.id)
            .where(Project.id == project_id, Membership.operator_id == session.operator_id)
        ).first()
        if row is None or not allowed(row[1], RIGHT):
            raise _Gone(CLOSE_NOT_A_MEMBER)
        return json.dumps(view(db, row[0], row[1]))


async def _watch(
    websocket: WebSocket, project_id: uuid.UUID, token: str | None, looks: anyio.CapacityLimiter
) -> None:
    factory: sessionmaker[Session] = websocket.app.state.sessions
    sent = None
    while True:
        current = await anyio.to_thread.run_sync(_look, factory, token, project_id, limiter=looks)
        if current != sent:
            with anyio.fail_after(SEND_TIMEOUT_SECONDS):
                await websocket.send_text(current)
            sent = current
        await anyio.sleep(LOOK_SECONDS)


async def _serve(
    websocket: WebSocket, project_id: uuid.UUID, token: str | None, looks: anyio.CapacityLimiter
) -> None:
    """Send the view until the browser leaves, says anything, or loses its access."""
    code = 1000

    async def watch() -> None:
        nonlocal code
        try:
            await _watch(websocket, project_id, token, looks)
        except _Gone as gone:
            code = gone.code
        except TimeoutError, OperationalError, WebSocketDisconnect, RuntimeError:
            code = 1011
        tasks.cancel_scope.cancel()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(watch)
        frame = await websocket.receive()
        if frame["type"] != "websocket.disconnect":
            code = 1008
        tasks.cancel_scope.cancel()
    with suppress(RuntimeError, WebSocketDisconnect):
        await websocket.close(code=code)


async def _deny(websocket: WebSocket, status: int, detail: str) -> None:
    if "websocket.http.response" in websocket.scope.get("extensions", {}):
        await websocket.send_denial_response(JSONResponse({"detail": detail}, status_code=status))
    else:
        await websocket.close(code=1008)


def build_router() -> APIRouter:
    router = APIRouter()
    views, looks = Views(), anyio.CapacityLimiter(MAX_LOOKS)
    signed_out = SlidingWindowLimiter(SIGNED_OUT_PER_MINUTE, 60)

    @router.websocket(LIVE_PATH)
    async def live(websocket: WebSocket, project_id: uuid.UUID) -> None:
        limiters: Limiters = websocket.app.state.limiters
        client = client_key(websocket.client.host if websocket.client else "unknown")
        if not limiters.requests.hit(client):
            await _deny(websocket, 429, "Too many requests. Try again later.")
            return
        if not same_origin(websocket.headers.get("origin"), websocket.headers.get("host")):
            await _deny(websocket, 403, "Cross-site request refused.")
            return
        token = websocket.cookies.get(SESSION_COOKIE)
        factory: sessionmaker[Session] = websocket.app.state.sessions
        operator_id = await anyio.to_thread.run_sync(_operator, factory, token)
        if operator_id is None:
            if not signed_out.hit(client):
                await _deny(websocket, 429, "Too many requests. Try again later.")
                return
            # Accepted first: a page cannot read the status of a refused handshake, and
            # would have to ask the API, which counts as activity.
            await websocket.accept()
            await websocket.close(code=CLOSE_SIGNED_OUT)
            return
        if not views.enter(operator_id):
            await _deny(websocket, 429, "Too many open pages. Close one.")
            return
        try:
            # The membership is checked before the first view is sent, and at each look.
            await websocket.accept()
            await _serve(websocket, project_id, token, looks)
        finally:
            views.leave(operator_id)

    @router.get("/api/projects/{project_id}/tasks/{task_id}")
    def task(task_id: uuid.UUID, access: CanRead, db: Db) -> TaskDetail:
        """One task in full, for the project's members."""
        found = db.scalar(
            select(Task).where(Task.id == task_id, Task.project_id == access.project.id)
        )
        if found is None:
            raise HTTPException(status_code=404, detail="No such task in this project.")
        delivery = db.get(Delivery, found.id)
        depends_on = db.scalars(
            select(TaskDependency.depends_on_task_id)
            .where(TaskDependency.task_id == found.id)
            .order_by(TaskDependency.depends_on_task_id)
        )
        return TaskDetail(
            id=found.id,
            status=found.status,
            parent_id=found.parent_task_id,
            depends_on=list(depends_on),
            commit=found.deliverable_ref,
            delivery_status=delivery.status if delivery else None,
            delivery_detail=delivery.detail if delivery else None,
            pull_number=delivery.pull_number if delivery else None,
            patch_available=delivery is not None
            and delivery.patch is not None
            and delivery.commit_sha == found.deliverable_ref,
            title=found.title,
            description=found.description,
            feedback=found.feedback,
        )

    return router
