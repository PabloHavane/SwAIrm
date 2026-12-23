"""Wakes, from the server to the agents that direct (docs/coordination/direction.md).

At a daemon's heartbeat, the server tells it which of its directors and managers have a
wake due: a signal without content. The agent's own call (``take_events``) then takes the
events, with the project's state, so that an event is delivered only once received.
"""

import uuid
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from swairm_server.agents import SUPERIORS
from swairm_server.db.models import Agent, Project, ProjectAgent, Task, WakeRequest
from swairm_server.direction import ACTING_ROLE, Seat, seat_of
from swairm_server.wakes import notify, take_wake, wake_due
from swairm_shared.protocol import MAX_WAKES_PER_HEARTBEAT, Wake

CLOSED: Final = ("done", "cancelled")


def _fall_back(db: Session, me: ProjectAgent, seat: Seat, now: datetime) -> None:
    """The rare periodic wake: nothing woke this agent for ``fallback_wake_interval``, and
    work is open under it, maybe stuck."""
    project = db.get_one(Project, me.project_id)
    last, waiting = db.execute(
        select(
            func.max(WakeRequest.delivered_at),
            func.count().filter(WakeRequest.delivered_at.is_(None)),
        ).where(WakeRequest.to_agent_id.in_(seat.leads))
    ).one()
    if waiting or (last or me.created_at) + project.fallback_wake_interval > now:
        return
    open_work = exists().where(Task.manager_id.in_(seat.leads), Task.status.not_in(CLOSED))
    if db.scalar(select(open_work)):
        notify(db, me.id, "Periodic check: look for stuck tasks and silent agents.")


def due_wakes(db: Session, daemon_id: uuid.UUID, now: datetime | None = None) -> list[Wake]:
    """The daemon's directors and managers to wake now. Repeated at each heartbeat until
    the agent takes its events."""
    now = now or datetime.now(UTC)
    members = db.scalars(
        select(ProjectAgent)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .join(Project, Project.id == ProjectAgent.project_id)
        .where(
            Agent.daemon_id == daemon_id,
            Project.status == "active",
            ACTING_ROLE.in_(sorted(SUPERIORS)),
        )
        .order_by(ProjectAgent.id)
    ).all()
    wakes: list[Wake] = []
    for me in members:
        seat = seat_of(db, me)
        _fall_back(db, me, seat, now)
        if wake_due(db, seat.leads, now):
            wakes.append(Wake(project_agent_id=me.id))
    return wakes[:MAX_WAKES_PER_HEARTBEAT]


def take_events(db: Session, me: ProjectAgent) -> list[dict[str, Any]]:
    """What woke this agent, oldest first. Taken once: the project's state tells the rest."""
    return [
        {
            "requested_at": request.requested_at.isoformat(),
            "kind": request.kind,
            **(
                {"event": request.reason}
                if request.kind == "event"
                else {
                    "from_agent_name": request.from_agent_name,
                    "written_by_another_agent": {"message": request.reason},
                }
            ),
        }
        for request in take_wake(db, seat_of(db, me).leads)
    ]
