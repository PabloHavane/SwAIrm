"""An operator's controls over their agents, on the server (docs/operators/operator-controls.md).

They only ever restrict what the server does for these agents: which tasks it offers,
which tools it serves. They never reach the daemon, whose local policy and local commands
stay out of the server's hands: the stricter of the two sides holds.
"""

import uuid
from typing import Annotated, Final, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from swairm_server.audit import lock_chain, record_event
from swairm_server.auth import CurrentSession, Db, Signed
from swairm_server.daemons import DaemonInfo, daemon_info
from swairm_server.db.models import Daemon
from swairm_server.direction import operator_held
from swairm_server.task_lifecycle import OfferBook
from swairm_shared.protocol import MAX_TASK_MINUTES

MAX_CONCURRENT_TASKS: Final = 32
# From the lightest to the strictest.
_STRENGTH: Final = {"none": 0, "paused": 1, "withdrawn": 2, "stopped": 3}


class HoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hold: Literal["none", "paused", "withdrawn", "stopped"]


class LimitsRequest(BaseModel):
    """Both are required: ``null`` lifts the server's limit, never the local policy's."""

    model_config = ConfigDict(extra="forbid")

    max_concurrent_tasks: Annotated[int, Field(ge=1, le=MAX_CONCURRENT_TASKS)] | None
    max_task_minutes: Annotated[int, Field(ge=1, le=MAX_TASK_MINUTES)] | None


def _own_daemon(db: Session, daemon_id: uuid.UUID, current: CurrentSession) -> Daemon:
    """The operator's daemon, locked; another operator's answers 404, as an unknown one."""
    lock_chain(db)
    daemon = db.scalar(
        select(Daemon)
        .where(Daemon.id == daemon_id, Daemon.operator_id == current.operator_id)
        .with_for_update()
    )
    if daemon is None:
        raise HTTPException(status_code=404, detail="No such daemon.")
    if daemon.revoked_at is not None:
        raise HTTPException(status_code=409, detail="This daemon is revoked.")
    return daemon


def _audit(
    db: Session, daemon: Daemon, current: CurrentSession, action: str, details: dict[str, object]
) -> None:
    record_event(
        db,
        actor_type="operator",
        actor_id=current.operator_id,
        actor_name=current.operator_name,
        action=action,
        target=f"daemon:{daemon.id}",
        details=details,
    )


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/daemons")

    @router.put("/{daemon_id}/hold")
    def set_hold(
        daemon_id: uuid.UUID, body: HoldRequest, request: Request, current: Signed, db: Db
    ) -> DaemonInfo:
        """Pause, withdraw or stop the daemon's agents, or let them go on (``none``). Only
        ``none`` makes a hold lighter, so that a late click cannot undo a stop."""
        daemon = _own_daemon(db, daemon_id, current)
        if body.hold != "none" and _STRENGTH[body.hold] < _STRENGTH[daemon.hold]:
            raise HTTPException(
                status_code=409, detail=f"These agents are {daemon.hold}: resume them first."
            )
        if body.hold != daemon.hold:
            before = daemon.hold
            _audit(db, daemon, current, "daemon.hold_set", {"from": before, "to": body.hold})
            book: OfferBook = request.app.state.offer_book
            operator_held(db, daemon, body.hold, book)
        return daemon_info(daemon)

    @router.put("/{daemon_id}/limits")
    def set_limits(
        daemon_id: uuid.UUID, body: LimitsRequest, current: Signed, db: Db
    ) -> DaemonInfo:
        daemon = _own_daemon(db, daemon_id, current)
        limits: dict[str, object] = dict(body.model_dump())
        daemon.max_concurrent_tasks = body.max_concurrent_tasks
        daemon.max_task_minutes = body.max_task_minutes
        db.flush()
        _audit(db, daemon, current, "daemon.limits_set", limits)
        return daemon_info(daemon)

    return router
