"""Requests to wake a director or a manager (docs/escalations.md, ADR 0007).

An agent wakes its direct superior only, and only so many times an hour. The server's own
events have no quota. Requests are never dropped: they wait, close ones are grouped into
one wake, and a wake delivers everything that waits for that agent.
"""

import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from swairm_server.db.models import Project, ProjectAgent, WakeRequest


def notify(db: Session, to_agent_id: uuid.UUID | None, reason: str) -> None:
    """The server asks for a wake about an event; ``reason`` holds no text by an agent."""
    if to_agent_id is None:
        return
    to = db.get_one(ProjectAgent, to_agent_id)
    db.add(
        WakeRequest(
            project_id=to.project_id,
            kind="event",
            to_agent_id=to.id,
            to_agent_name=to.agent_name,
            reason=reason,
        )
    )
    db.flush()


def pending_from(db: Session, agent_id: uuid.UUID) -> int:
    waiting = select(func.count()).where(
        WakeRequest.from_agent_id == agent_id, WakeRequest.delivered_at.is_(None)
    )
    return db.scalar(waiting) or 0


QUOTA_PERIOD: Final = timedelta(hours=1)


def _within_quota(db: Session, agent_id: uuid.UUID, quota: int, now: datetime) -> bool:
    """Whether this agent caused fewer wakes than its quota in the last hour. Requests
    delivered together are one wake."""
    caused = db.scalar(
        select(func.count(WakeRequest.delivered_at.distinct())).where(
            WakeRequest.from_agent_id == agent_id,
            WakeRequest.delivered_at > now - QUOTA_PERIOD,
        )
    )
    return (caused or 0) < quota


def _due(db: Session, places: Collection[uuid.UUID], now: datetime) -> list[WakeRequest]:
    """The requests waiting for an agent, oldest first; empty if it is not to be woken now.
    ``places`` are those it leads: the acting interim gets the director's too."""
    waiting = list(
        db.scalars(
            select(WakeRequest)
            .where(WakeRequest.to_agent_id.in_(places), WakeRequest.delivered_at.is_(None))
            .order_by(WakeRequest.requested_at, WakeRequest.id)
        )
    )
    if not waiting:
        return []
    project = db.get_one(Project, waiting[0].project_id)
    allowed = {
        sender: sender is None or _within_quota(db, sender, project.wake_quota, now)
        for sender in {request.from_agent_id for request in waiting}
    }
    # The window opens with the first request that may wake: later ones join it.
    first = next((r for r in waiting if allowed[r.from_agent_id]), None)
    if first is None or first.requested_at + project.wake_grouping_window > now:
        return []
    return waiting


def wake_due(db: Session, places: Collection[uuid.UUID], now: datetime) -> bool:
    return bool(_due(db, places, now))


def take_wake(
    db: Session, places: Collection[uuid.UUID], now: datetime | None = None
) -> list[WakeRequest]:
    """The requests of one wake, oldest first, marked delivered; empty if it is not to
    be woken now. The caller holds the audit chain's lock."""
    now = now or datetime.now(UTC)
    waiting = _due(db, places, now)
    # The agent wakes anyway: what waited beyond a quota goes with it. This wake counts for
    # every sender whose requests it carries, so a quota limits deliveries, not only causes.
    for request in waiting:
        request.delivered_at = now
    db.flush()
    return waiting
