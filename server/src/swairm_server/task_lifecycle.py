"""Task states, their transitions, and how tasks reach workers (docs/task-lifecycle.md).

Every status change goes through ``transition``, which refuses any move not listed in
``TRANSITIONS`` and audits the others. Tasks reach workers by push (ADR 0012): at each
heartbeat of a daemon, the server assigns ready tasks to the idle workers that daemon
runs, in the task's team, and offers them. The daemon's acceptance starts the work;
its refusal, or no answer within ``OFFER_SECONDS``, puts the task back to ``ready``.
"""

import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import exists, select
from sqlalchemy.orm import Session, aliased

from swairm_server.audit import record_event
from swairm_server.db.models import (
    Agent,
    Membership,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_server.projects import allowed
from swairm_shared.protocol import (
    AGENT_NAME_PATTERN,
    HEARTBEAT_SECONDS,
    MAX_TASK_DESCRIPTION_CHARS,
    MAX_TASK_MINUTES,
    MAX_TASK_TITLE_CHARS,
    TaskOffer,
)

# Allowed moves; anything else is refused. Who may trigger each one is up to the
# caller: the server alone, a worker tool, a manager tool (#27) or a human (#30).
TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "created": frozenset({"ready", "cancelled"}),
    "ready": frozenset({"assigned", "cancelled"}),
    "assigned": frozenset({"in_progress", "ready", "cancelled"}),
    "in_progress": frozenset({"in_review", "ready", "failed", "cancelled"}),
    "in_review": frozenset({"done", "awaiting_approval", "ready", "cancelled"}),
    "awaiting_approval": frozenset({"done", "ready", "cancelled"}),
    "failed": frozenset({"ready", "cancelled"}),
    "done": frozenset(),
    "cancelled": frozenset(),
}
# Statuses in which a task is held by its assignee.
HELD: Final = ("assigned", "in_progress")
# An offer the daemon neither accepts nor refuses in this time goes back to ready.
OFFER_SECONDS: Final = 300
# A task in progress for longer than any daemon's policy allows, plus a margin for the
# daemon's own report, is released: its daemon went silent.
WORK_DEADLINE_SECONDS: Final = MAX_TASK_MINUTES * 60 + 3600
# Pings jitter around the heartbeat: a daemon's turn may come this much early, which the
# next turn makes up for (``OfferBook.due``).
TURN_TOLERANCE_SECONDS: Final = 5
# A task a worker refused is not offered to that worker again for this long.
REFUSAL_BACKOFF_SECONDS: Final = 300
# Offers sent at one heartbeat, at most.
MAX_OFFERS_PER_HEARTBEAT: Final = 8
# Commits by agents use addresses under a reserved domain, which never routes mail.
AGENT_EMAIL_DOMAIN: Final = "agents.swairm.invalid"
# The human right an agent's operator needs for the agent to work on tasks.
WORK_RIGHT: Final = "task.work"


class InvalidTransition(Exception):
    """A status change that the state machine does not allow."""


@dataclass(frozen=True)
class Actor:
    """Who caused a transition, for the audit log."""

    type: str
    id: uuid.UUID | None
    name: str


SYSTEM: Final = Actor("system", None, "server")


def transition(db: Session, task: Task, to: str, actor: Actor, reason: str | None = None) -> None:
    """Move ``task`` to ``to``, in the caller's transaction, and audit it."""
    if to not in TRANSITIONS.get(task.status, frozenset()):
        raise InvalidTransition(f"{task.status} -> {to}")
    details = {"from": task.status, "to": to}
    if reason is not None:
        details["reason"] = reason
    task.status = to
    if to == "ready":
        # Back in the pool: the next worker is chosen afresh. Elsewhere the assignee
        # stays, as the author of the work under review, done or failed.
        task.assignee_id = task.assignee_name = None
    if to == "done":
        # Consecutive failures only (ADR 0007); failure_count is never reset.
        task.attempt_count = 0
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="task.status_changed",
        target=f"task:{task.id}",
        details=details,
        project_id=task.project_id,
    )
    if to == "done":
        promote_ready(db, [task.project_id])


def promote_ready(db: Session, project_ids: list[uuid.UUID]) -> int:
    """Move to ``ready`` the published tasks (they have a manager) of these projects
    whose dependencies are all ``done``; returns how many moved."""
    dependency = aliased(Task)
    blocked = exists().where(
        TaskDependency.task_id == Task.id,
        dependency.id == TaskDependency.depends_on_task_id,
        dependency.status != "done",
    )
    tasks = db.scalars(
        select(Task)
        .where(
            Task.project_id.in_(project_ids),
            Task.status == "created",
            Task.manager_id.is_not(None),
            ~blocked,
        )
        .order_by(Task.created_at, Task.id)
        .with_for_update(skip_locked=True)
    ).all()
    for task in tasks:
        transition(db, task, "ready", SYSTEM, "dependencies_done")
    return len(tasks)


def agent_identity(agent: Agent) -> tuple[str, str]:
    """The Git name and address an agent commits under (docs/daemon-protocol.md)."""
    name = re.sub(r"[^A-Za-z0-9 ._-]", "-", agent.name).strip(" ._-")[:64] or "agent"
    if not re.fullmatch(AGENT_NAME_PATTERN, name):
        name = "agent"
    return name, f"agent-{agent.id.hex}@{AGENT_EMAIL_DOMAIN}"


@dataclass
class OfferBook:
    """What the server remembers about offers, in memory (single server worker in
    alpha): a refused task waits ``REFUSAL_BACKOFF_SECONDS`` before going to the same
    worker again, and each daemon gets one round of offers per heartbeat interval."""

    clock: Callable[[], float] = time.monotonic
    _refused: dict[tuple[uuid.UUID, uuid.UUID], float] = field(default_factory=dict)
    _next_turn: dict[uuid.UUID, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def due(self, daemon_id: uuid.UUID) -> bool:
        """Whether the daemon's round of offers is due; if so, it is taken.

        At most one per heartbeat interval on average, however often the daemon
        pings or reconnects."""
        with self._lock:
            now = self.clock()
            turn = self._next_turn.get(daemon_id, now)
            if now < turn - TURN_TOLERANCE_SECONDS:
                return False
            self._next_turn = {d: t for d, t in self._next_turn.items() if t > now}
            self._next_turn[daemon_id] = max(turn, now) + HEARTBEAT_SECONDS
            return True

    def refused(self, task_id: uuid.UUID, worker_id: uuid.UUID) -> None:
        with self._lock:
            now = self.clock()
            self._refused = {k: t for k, t in self._refused.items() if t > now}
            self._refused[(task_id, worker_id)] = now + REFUSAL_BACKOFF_SECONDS

    def blocked(self, task_id: uuid.UUID, worker_id: uuid.UUID) -> bool:
        with self._lock:
            return self._refused.get((task_id, worker_id), 0) > self.clock()


def _workers(db: Session, daemon_id: uuid.UUID) -> list[tuple[ProjectAgent, Agent]]:
    """The daemon's agents that may take a task now: workers with a superior, in an
    active project, whose operator's role allows work, holding no task."""
    busy = exists().where(Task.assignee_id == ProjectAgent.id, Task.status.in_(HELD))
    rows = db.execute(
        select(ProjectAgent, Agent, Membership.role)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .join(Project, Project.id == ProjectAgent.project_id)
        .join(
            Membership,
            (Membership.project_id == ProjectAgent.project_id)
            & (Membership.operator_id == Agent.operator_id),
        )
        .where(
            Agent.daemon_id == daemon_id,
            ProjectAgent.agent_role == "worker",
            ProjectAgent.reports_to_id.is_not(None),
            Project.status == "active",
            ~busy,
        )
        .order_by(ProjectAgent.created_at, ProjectAgent.id)
    ).all()
    return [(worker, agent) for worker, agent, role in rows if allowed(role, WORK_RIGHT)]


def expire_offers(db: Session, now: datetime | None = None) -> int:
    """Put back to ``ready`` the tasks offered more than ``OFFER_SECONDS`` ago and
    never accepted; returns how many."""
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=OFFER_SECONDS)
    tasks = db.scalars(
        select(Task)
        .where(Task.status == "assigned", Task.updated_at < cutoff)
        .with_for_update(skip_locked=True)
    ).all()
    for task in tasks:
        transition(db, task, "ready", SYSTEM, "offer_expired")
    return len(tasks)


def release_overdue(db: Session, now: datetime | None = None) -> int:
    """Take back the tasks in progress for longer than ``WORK_DEADLINE_SECONDS``, each
    counted as a failed attempt (ADR 0007); returns how many.

    A task's row does not change while it is in progress, so ``updated_at`` is when
    the work started."""
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=WORK_DEADLINE_SECONDS)
    tasks = db.scalars(
        select(Task)
        .where(Task.status == "in_progress", Task.updated_at < cutoff)
        .with_for_update(skip_locked=True)
    ).all()
    for task in tasks:
        _count_failure(db, task, SYSTEM, "deadline_exceeded")
    return len(tasks)


def assign_for_daemon(db: Session, daemon_id: uuid.UUID, book: OfferBook) -> list[TaskOffer]:
    """Assign ready tasks to the daemon's idle workers, one each; the offers to send.

    A task goes only to a worker of its team: one reporting to the task's manager. The
    caller holds the audit chain's lock (``lock_chain``), so no worker changes place, and
    no other connection assigns, until the transaction ends."""
    workers = _workers(db, daemon_id)
    if not workers:
        return []
    promote_ready(db, sorted({worker.project_id for worker, _ in workers}))
    offers: list[TaskOffer] = []
    for worker, agent in workers:
        if len(offers) >= MAX_OFFERS_PER_HEARTBEAT:
            break
        candidates = db.scalars(
            select(Task)
            .where(
                Task.project_id == worker.project_id,
                Task.status == "ready",
                Task.manager_id == worker.reports_to_id,
            )
            .order_by(Task.created_at, Task.id)
            .limit(MAX_OFFERS_PER_HEARTBEAT * 4)
            .with_for_update(skip_locked=True)
        ).all()
        task = next((t for t in candidates if not book.blocked(t.id, worker.id)), None)
        if task is None:
            continue
        transition(db, task, "assigned", SYSTEM, "offered")
        task.assignee_id, task.assignee_name = worker.id, worker.agent_name
        name, email = agent_identity(agent)
        offers.append(
            TaskOffer(
                task_id=task.id,
                agent_name=name,
                agent_email=email,
                title=_clip_title(task.title),
                description=task.description[:MAX_TASK_DESCRIPTION_CHARS],
            )
        )
    db.flush()
    return offers


def _clip_title(title: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]", " ", title).strip()[:MAX_TASK_TITLE_CHARS]
    return clean or "(untitled)"


def _held_by_daemon(db: Session, daemon_id: uuid.UUID, task_id: uuid.UUID) -> Task | None:
    return db.scalars(
        select(Task)
        .join(ProjectAgent, ProjectAgent.id == Task.assignee_id)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .where(Task.id == task_id, Agent.daemon_id == daemon_id, Task.status.in_(HELD))
        .with_for_update(of=Task)
    ).one_or_none()


def daemon_answered(
    db: Session, daemon_id: uuid.UUID, task_id: uuid.UUID, accepted: bool, book: OfferBook
) -> bool:
    """Apply a daemon's answer to an offer; True if it changed the task.

    Only a task offered to one of that daemon's agents, and not yet accepted, moves:
    a report never changes another daemon's task."""
    task = _held_by_daemon(db, daemon_id, task_id)
    if task is None or task.status != "assigned":
        return False
    if accepted:
        transition(db, task, "in_progress", SYSTEM, "accepted")
    else:
        if task.assignee_id is not None:
            book.refused(task.id, task.assignee_id)
        transition(db, task, "ready", SYSTEM, "refused")
    return True


def _count_failure(db: Session, task: Task, actor: Actor, reason: str) -> str:
    """Count a failed attempt, then back to ``ready``, or ``failed`` once
    ``max_attempts`` consecutive failures are reached (ADR 0007)."""
    project = db.get_one(Project, task.project_id)
    task.attempt_count += 1
    task.failure_count += 1
    to = "failed" if task.attempt_count >= project.max_attempts else "ready"
    transition(db, task, to, actor, reason)
    return to


def report_failure(db: Session, task: Task, actor: Actor) -> str:
    """The worker gives up on its task; returns the task's new status."""
    return _count_failure(db, task, actor, "reported_failure")


def submitted(db: Session, task: Task, actor: Actor) -> None:
    """The worker's final work arrived: the task waits for its review."""
    transition(db, task, "in_review", actor, "submitted")
