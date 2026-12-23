"""Who is there, and who directs the project now (docs/coordination/direction.md).

An agent's presence follows its daemon: its connection, its heartbeats and its operator's
local commands. When the director is away, its seat passes to the interim the lead owner
designated, and comes back when the director does. With nobody to direct, workers finish
their current tasks and the project goes on standby.

The chart never changes for that: the interim keeps its own place and acts from the
director's (``seat_of``). All changes here are made under the audit chain's lock.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import ColumnElement, and_, case, exists, or_, select
from sqlalchemy.orm import Session

from swairm_server.audit import record_event
from swairm_server.db.models import (
    Agent,
    Approval,
    Daemon,
    Delivery,
    Membership,
    Project,
    ProjectAgent,
    Task,
)
from swairm_server.deliveries import stop_merges
from swairm_server.projects import INTERIM_ROLES
from swairm_server.task_lifecycle import HELD, SYSTEM, OfferBook, transition
from swairm_server.wakes import notify

# A daemon unheard of for this long is offline. It pings every 20 seconds, and
# ``last_seen_at`` is precise to the minute.
OFFLINE_AFTER: Final = timedelta(minutes=5)
# A paused agent takes no new task, but its tools still run.
PRESENT: Final = ("online", "paused")
MAX_CANDIDATES_SHOWN: Final = 10

# The role an agent acts with, for a query on ProjectAgent joined with Project.
ACTING_ROLE: Final[ColumnElement[str]] = case(
    (and_(Project.direction == "interim", Project.interim_id == ProjectAgent.id), "director"),
    else_=ProjectAgent.agent_role,
)


@dataclass(frozen=True)
class Seat:
    """What an agent acts as now."""

    agent_role: str
    # The places whose team and tasks are this agent's: its own, and the director's while
    # it is the acting interim.
    leads: tuple[uuid.UUID, ...]
    # The place that new top-level work and team messages go under.
    chair: uuid.UUID


def director_of(db: Session, project_id: uuid.UUID) -> ProjectAgent | None:
    return db.scalar(
        select(ProjectAgent).where(
            ProjectAgent.project_id == project_id, ProjectAgent.agent_role == "director"
        )
    )


def seat_of(db: Session, me: ProjectAgent) -> Seat:
    project = db.get_one(Project, me.project_id)
    if project.direction != "interim" or project.interim_id != me.id:
        return Seat(me.agent_role, (me.id,), me.id)
    director = director_of(db, me.project_id)
    if director is None:
        # The lead owner has no agent here: the interim directs from its own place.
        return Seat("director", (me.id,), me.id)
    return Seat("director", (me.id, director.id), director.id)


# --- Presence ------------------------------------------------------------------------


def set_presence(db: Session, agents: Sequence[Agent], status: str, reason: str) -> None:
    """Record the agents' new status, and tell their superiors who joined or left."""
    for agent in agents:
        if agent.status == status:
            continue
        before, agent.status = agent.status, status
        db.flush()
        record_event(
            db,
            actor_type="system",
            actor_id=None,
            actor_name="server",
            action="agent.status_changed",
            target=f"agent:{agent.id}",
            details={"from": before, "to": status, "reason": reason},
        )
        if (before in PRESENT) == (status in PRESENT):
            continue
        members = db.execute(
            select(ProjectAgent.id, ProjectAgent.reports_to_id).where(
                ProjectAgent.agent_id == agent.id, ProjectAgent.reports_to_id.is_not(None)
            )
        ).all()
        for member_id, superior_id in members:
            text = f"Agent {member_id} of your team is now {status}."
            notify(db, superior_id, text, about=member_id)


def _agents_of(db: Session, daemon_id: uuid.UUID) -> Sequence[Agent]:
    return db.scalars(select(Agent).where(Agent.daemon_id == daemon_id).order_by(Agent.id)).all()


def daemon_connected(
    db: Session, daemon_id: uuid.UUID, status: str, book: OfferBook | None = None
) -> None:
    """A daemon said hello: its agents are as it says, whatever they were before. ``book``
    is as for ``daemon_commanded``."""
    agents, daemon = _agents_of(db, daemon_id), _reported(db, daemon_id, status)
    if status == "stopped":
        # It serves no tool, and its report may have been lost: nobody works on its tasks.
        _leave_alone(book, withdraw(db, agents, "stopped"))
    else:
        set_presence(db, agents, held_status(daemon), "connected")
    _settle(db, _projects_of(db, daemon_id))


def daemon_commanded(
    db: Session, daemon_id: uuid.UUID, event: str, book: OfferBook | None = None
) -> None:
    """The operator paused, resumed, withdrew or stopped their agents, locally. ``book``
    keeps a task from going straight back to the worker that left it."""
    if event in ("paused", "resumed"):
        daemon = _reported(db, daemon_id, "paused" if event == "paused" else "online")
        set_presence(db, _agents_of(db, daemon_id), held_status(daemon), event)
    elif event in ("withdrawn", "emergency_stop"):
        agents, _ = _agents_of(db, daemon_id), _reported(db, daemon_id, "stopped")
        _leave_alone(book, withdraw(db, agents, event))
        if event == "emergency_stop":
            _cancel_requests(db, agents, event)
    else:
        return
    _settle(db, _projects_of(db, daemon_id))


def _reported(db: Session, daemon_id: uuid.UUID, status: str) -> Daemon:
    daemon = db.get_one(Daemon, daemon_id, with_for_update=True, populate_existing=True)
    daemon.reported = status
    return daemon


def held_status(daemon: Daemon) -> str:
    """The status of a connected daemon's agents: the stricter of what the daemon says and
    what its operator asked for on the server."""
    if daemon.reported == "stopped" or daemon.hold in ("withdrawn", "stopped"):
        return "stopped"
    return "paused" if "paused" in (daemon.reported, daemon.hold) else "online"


def operator_held(db: Session, daemon: Daemon, hold: str, book: OfferBook | None = None) -> None:
    """The operator paused, withdrew, stopped or let go of this daemon's agents, on the
    server. The caller holds the audit chain's lock and the daemon's row."""
    daemon.hold = hold
    db.flush()
    agents = _agents_of(db, daemon.id)
    if hold in ("withdrawn", "stopped"):
        reason = "withdrawn" if hold == "withdrawn" else "emergency_stop"
        _leave_alone(book, withdraw(db, agents, reason))
        if hold == "stopped":
            _cancel_requests(db, agents, reason)
    elif silent(daemon, datetime.now(UTC)):
        # Nobody is there to pause or to resume.
        set_presence(db, agents, "offline", "silent")
    else:
        set_presence(db, agents, held_status(daemon), "paused" if hold == "paused" else "resumed")
    _settle(db, _projects_of(db, daemon.id))


def daemon_revoked(db: Session, daemon_id: uuid.UUID) -> None:
    """The operator revoked this daemon: whatever its agents were asked before, their tasks
    go back, and nothing they asked for or accepted goes on. The caller holds the audit
    chain's lock. Doing it again changes nothing."""
    agents = _agents_of(db, daemon_id)
    withdraw(db, agents, "daemon_revoked")
    _cancel_requests(db, agents, "daemon_revoked")
    _settle(db, _projects_of(db, daemon_id))


def silent(daemon: Daemon, now: datetime) -> bool:
    return daemon.last_seen_at is None or daemon.last_seen_at < now - OFFLINE_AFTER


def _leave_alone(book: OfferBook | None, left: list[tuple[uuid.UUID, uuid.UUID]]) -> None:
    if book is None:
        return
    for task_id, worker_id in left:
        book.refused(task_id, worker_id)


def withdraw(
    db: Session, agents: Sequence[Agent], reason: str
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """The agents left: their tasks go back to the pool. Their operator's decision is no
    failure of the task, and the work already sent is kept. Returns each task and the worker
    that held it."""
    set_presence(db, agents, "stopped", reason)
    tasks = db.scalars(
        select(Task)
        .join(ProjectAgent, ProjectAgent.id == Task.assignee_id)
        .where(ProjectAgent.agent_id.in_([agent.id for agent in agents]), Task.status.in_(HELD))
        .order_by(Task.id)
        .with_for_update(of=Task)
    ).all()
    left = []
    for task in tasks:
        if (worker := task.assignee_id) is None:
            continue
        if task.reserved_for_id == worker:
            # Nobody else could take it.
            task.reserved_for_id = None
        transition(db, task, "ready", SYSTEM, reason)
        text = f"Agent {worker} of your team is now stopped."
        notify(db, task.manager_id, text, about=worker, left=task.id)
        left.append((task.id, worker))
    return left


def _places_of(db: Session, agents: Sequence[Agent]) -> list[uuid.UUID]:
    ids = [agent.id for agent in agents]
    return list(db.scalars(select(ProjectAgent.id).where(ProjectAgent.agent_id.in_(ids))))


def _cancel_requests(db: Session, agents: Sequence[Agent], reason: str) -> None:
    """An emergency stop, or the end of a daemon, cancels what the agents were asking of
    humans (ADR 0006). Work they had accepted goes back to review."""
    requests = db.scalars(
        select(Approval)
        .join(ProjectAgent, ProjectAgent.id == Approval.requested_by_id)
        .where(
            ProjectAgent.agent_id.in_([agent.id for agent in agents]),
            Approval.decision == "pending",
        )
        .order_by(Approval.id)
    ).all()
    stop_merges(db, _places_of(db, agents))
    for request in requests:
        request.decision, request.decided_at = "cancelled", datetime.now(UTC)
        db.flush()
        record_event(
            db,
            actor_type="system",
            actor_id=None,
            actor_name="server",
            action="approval.cancelled",
            target=f"approval:{request.id}",
            details={"kind": request.kind, "reason": reason},
            project_id=request.project_id,
        )
        if request.task_id is None:
            continue
        task = db.get_one(Task, request.task_id, with_for_update=True, populate_existing=True)
        if task.status == "awaiting_approval":
            transition(db, task, "in_review", SYSTEM, "request_cancelled")
            notify(db, task.manager_id, f"Task {task.id} waits for a review again.")


def _projects_of(db: Session, daemon_id: uuid.UUID) -> list[uuid.UUID]:
    """The projects this daemon's agents take part in."""
    return list(
        db.scalars(
            select(ProjectAgent.project_id)
            .join(Agent, Agent.id == ProjectAgent.agent_id)
            .where(Agent.daemon_id == daemon_id)
            .distinct()
            .order_by(ProjectAgent.project_id)
        )
    )


def _still_engaged() -> ColumnElement[bool]:
    """Whether an agent still holds a task, waits for a human's decision, or accepted work
    that is not merged yet."""
    return exists().where(
        ProjectAgent.agent_id == Agent.id,
        or_(
            exists().where(Task.assignee_id == ProjectAgent.id, Task.status.in_(HELD)),
            exists().where(
                Approval.requested_by_id == ProjectAgent.id, Approval.decision == "pending"
            ),
            exists().where(
                Delivery.accepted_by_id == ProjectAgent.id, Delivery.status == "merging"
            ),
        ),
    )


def _refresh_presence(db: Session, daemon_id: uuid.UUID, now: datetime) -> list[uuid.UUID]:
    """This daemon is alive; look at the others it shares projects with. Returns these
    projects."""
    set_presence(
        db,
        [a for a in _agents_of(db, daemon_id) if a.status == "offline"],
        held_status(db.get_one(Daemon, daemon_id, populate_existing=True)),
        "heartbeat",
    )
    projects = _projects_of(db, daemon_id)
    others = db.execute(
        select(Agent, Daemon.revoked_at)
        .join(Daemon, Daemon.id == Agent.daemon_id)
        .where(
            Agent.daemon_id != daemon_id,
            or_(Agent.status != "stopped", Daemon.revoked_at.is_not(None) & _still_engaged()),
            exists().where(
                ProjectAgent.agent_id == Agent.id, ProjectAgent.project_id.in_(projects)
            ),
            or_(
                Daemon.revoked_at.is_not(None),
                Daemon.last_seen_at.is_(None),
                Daemon.last_seen_at < now - OFFLINE_AFTER,
            ),
        )
        .order_by(Agent.id)
    ).all()
    # A revoked daemon never comes back: its agents' tasks are taken back at once.
    if revoked := [agent for agent, revoked_at in others if revoked_at is not None]:
        withdraw(db, revoked, "daemon_revoked")
        _cancel_requests(db, revoked, "daemon_revoked")
    set_presence(
        db, [agent for agent, revoked_at in others if revoked_at is None], "offline", "silent"
    )
    return projects


# --- Direction -----------------------------------------------------------------------


def _directs(db: Session, project: Project) -> str:
    """Who may direct the project now: ``director``, ``interim`` or ``none``."""
    director = director_of(db, project.id)
    if director is not None:
        if db.get_one(Agent, director.agent_id).status in PRESENT:
            return "director"
    elif project.interim_id is None:
        # Still being set up: nobody is missing.
        return "director"
    interim = db.execute(
        select(ProjectAgent.id)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .join(
            Membership,
            (Membership.project_id == ProjectAgent.project_id)
            & (Membership.operator_id == Agent.operator_id),
        )
        .where(
            ProjectAgent.id == project.interim_id,
            Agent.status.in_(PRESENT),
            # Leading agents needs its own operator's consent, as for a manager.
            ProjectAgent.manager_consent_at.is_not(None),
            Membership.role.in_(sorted(INTERIM_ROLES)),
        )
    ).first()
    return "interim" if interim is not None else "none"


def _audit(db: Session, project: Project, action: str, before: str, to: str) -> None:
    record_event(
        db,
        actor_type="system",
        actor_id=None,
        actor_name="server",
        action=action,
        target=f"project:{project.id}",
        details={"from": before, "to": to},
        project_id=project.id,
    )


def interim_candidates(db: Session, project: Project) -> list[str]:
    """The names of the agents that could be the interim, while none is designated."""
    if project.interim_id is not None or project.status == "archived":
        return []
    return list(
        db.scalars(
            select(ProjectAgent.agent_name)
            .join(Agent, Agent.id == ProjectAgent.agent_id)
            .join(Daemon, Daemon.id == Agent.daemon_id)
            .join(
                Membership,
                (Membership.project_id == ProjectAgent.project_id)
                & (Membership.operator_id == Agent.operator_id),
            )
            .where(
                ProjectAgent.project_id == project.id,
                ProjectAgent.agent_role != "director",
                ProjectAgent.manager_consent_at.is_not(None),
                Membership.role.in_(sorted(INTERIM_ROLES)),
                Daemon.revoked_at.is_(None),
            )
            .order_by(ProjectAgent.created_at, ProjectAgent.id)
            .limit(MAX_CANDIDATES_SHOWN)
        )
    )


def settle_direction(db: Session, project: Project) -> None:
    """Pass the director's seat to the interim, or back; on standby when nobody has it."""
    if project.status == "archived":
        return
    before, to = project.direction, _directs(db, project)
    if to != before:
        project.direction = to
        db.flush()
        _audit(db, project, "project.direction_changed", before, to)
        if to == "interim":
            notify(db, project.interim_id, "The director is away: you direct the project now.")
        elif to == "director" and (director := director_of(db, project.id)) is not None:
            notify(db, director.id, "You direct the project again.")
    if to == "none":
        working = exists().where(Task.project_id == project.id, Task.status.in_(HELD))
        status = "active" if db.scalar(select(working)) else "standby"
    else:
        status = "active"
    if project.status != status and not (to == "none" and project.status == "standby"):
        previous, project.status = project.status, status
        db.flush()
        _audit(db, project, "project.status_changed", previous, status)


def heartbeat(db: Session, daemon_id: uuid.UUID, now: datetime | None = None) -> None:
    """At a daemon's heartbeat: who is there, and who directs, in its projects. With no
    daemon connected there is nobody to pass a seat to."""
    _settle(db, _refresh_presence(db, daemon_id, now or datetime.now(UTC)))


def _settle(db: Session, projects: Sequence[uuid.UUID]) -> None:
    for project_id in projects:
        settle_direction(db, db.get_one(Project, project_id, populate_existing=True))
