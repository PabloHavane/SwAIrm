"""Requests to wake a director or a manager (docs/coordination/escalations.md, ADR 0007).

An agent wakes its direct superior only, and only so many times an hour. The server's own
events have no quota. Requests are never dropped: they wait, close ones are grouped into
one wake, and a wake delivers everything that waits for that agent.
"""

import json
import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from swairm_server.db.models import Project, ProjectAgent, WakeRequest

# How many of the tasks an agent left are named in the event that waits about it.
MAX_TASKS_NAMED: Final = 20


def notify(
    db: Session,
    to_agent_id: uuid.UUID | None,
    reason: str,
    about: uuid.UUID | None = None,
    left: uuid.UUID | None = None,
) -> None:
    """The server asks for a wake about an event; ``reason`` holds no text by an agent.

    ``about`` names the agent whose daemon can cause such events at will: one waits at a
    time, with its last state, and they wake within the project's quota. ``left`` is a task
    that agent no longer holds: later states do not erase it."""
    if to_agent_id is None:
        return
    tasks = [f"It left task {left}, which is ready again."] if left is not None else []
    if about is not None:
        waiting = db.scalar(
            select(WakeRequest).where(
                WakeRequest.to_agent_id == to_agent_id,
                WakeRequest.about_agent_id == about,
                WakeRequest.delivered_at.is_(None),
            )
        )
        if waiting is not None:
            named = waiting.reason.splitlines()[1:]
            tasks = [line for line in named if line not in tasks] + tasks
            waiting.reason = "\n".join([reason, *tasks[-MAX_TASKS_NAMED:]])
            db.flush()
            return
    to = db.get_one(ProjectAgent, to_agent_id)
    db.add(
        WakeRequest(
            project_id=to.project_id,
            kind="event",
            to_agent_id=to.id,
            to_agent_name=to.agent_name,
            about_agent_id=about,
            reason="\n".join([reason, *tasks]),
        )
    )
    db.flush()


def pending_from(db: Session, agent_id: uuid.UUID) -> int:
    waiting = select(func.count()).where(
        WakeRequest.from_agent_id == agent_id, WakeRequest.delivered_at.is_(None)
    )
    return db.scalar(waiting) or 0


QUOTA_PERIOD: Final = timedelta(hours=1)
# The text one wake carries at most, as JSON; the rest waits for the next one.
MAX_WAKE_BYTES: Final = 100_000


def _within_quota(db: Session, request: WakeRequest, quota: int, now: datetime) -> bool:
    """Whether the agent behind this request caused fewer wakes than its quota in the last
    hour. Requests delivered together are one wake. Its own requests and the events about
    its presence count apart."""
    if request.from_agent_id is not None:
        same = WakeRequest.from_agent_id == request.from_agent_id
    elif request.about_agent_id is not None:
        same = WakeRequest.about_agent_id == request.about_agent_id
    else:
        return True
    caused = db.scalar(
        select(func.count(WakeRequest.delivered_at.distinct())).where(
            same,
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
    behind = {(r.from_agent_id, r.about_agent_id): r for r in waiting}
    allowed = {
        who: _within_quota(db, request, project.wake_quota, now) for who, request in behind.items()
    }
    # The window opens with the first request that may wake: later ones join it.
    first = next((r for r in waiting if allowed[(r.from_agent_id, r.about_agent_id)]), None)
    if first is None or first.requested_at + project.wake_grouping_window > now:
        return []
    size = 0
    carried: list[WakeRequest] = []
    for request in waiting:
        size += len(json.dumps(request.reason)) + 200
        if carried and size > MAX_WAKE_BYTES:
            break
        carried.append(request)
    return carried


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
