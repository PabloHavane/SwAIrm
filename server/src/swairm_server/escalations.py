"""Escalations to an agent's superior, and tasks held for humans (docs/coordination/escalations.md).

The failure ladder itself lives in ``task_lifecycle``: the server climbs it, whatever the
agents do. Here, an agent asks to wake its direct superior, and an owner or a maintainer
decides what becomes of a task that reached the humans.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from swairm_server.audit import record_event
from swairm_server.auth import Db
from swairm_server.db.models import ProjectAgent, Task, WakeRequest
from swairm_server.direction import seat_of
from swairm_server.management import Refusal
from swairm_server.projects import Permission, ProjectAccess, lock_access
from swairm_server.task_lifecycle import Actor, transition, waits_for_humans, would_finish
from swairm_server.wakes import notify, pending_from
from swairm_shared.tools import Comment, Escalate, ReportProgress

MAX_LISTED: Final = 100
# Provisional technical limit: requests of one agent that wait for delivery.
MAX_PENDING: Final = 20

CanRead = Annotated[ProjectAccess, Depends(Permission("escalations.read"))]
CanDecide = Annotated[ProjectAccess, Depends(Permission("escalations.decide"))]


# --- Agents --------------------------------------------------------------------------


def _wake_superior(
    db: Session, me: ProjectAgent, actor: Actor, kind: str, reason: str
) -> dict[str, Any]:
    if me.reports_to_id is None:
        raise Refusal("You have no superior: tell your operator.")
    if me.reports_to_id in seat_of(db, me).leads:
        raise Refusal("You act as the director now: tell your operator.")
    if pending_from(db, me.id) >= MAX_PENDING:
        raise Refusal("Too many of your requests wait already: your superior will read them.")
    superior = db.get_one(ProjectAgent, me.reports_to_id)
    request = WakeRequest(
        project_id=me.project_id,
        kind=kind,
        from_agent_id=me.id,
        from_agent_name=me.agent_name,
        to_agent_id=superior.id,
        to_agent_name=superior.agent_name,
        reason=reason,
    )
    db.add(request)
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="wake.requested",
        target=f"project_agent:{superior.id}",
        # Written by the agent: untrusted text.
        details={"kind": kind, "message": reason},
        project_id=me.project_id,
    )
    return {"sent_to": superior.agent_name}


def report_progress(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ReportProgress
) -> dict[str, Any]:
    return _wake_superior(db, me, actor, "progress", arguments.message)


def escalate(db: Session, me: ProjectAgent, actor: Actor, arguments: Escalate) -> dict[str, Any]:
    return _wake_superior(db, me, actor, "escalation", arguments.reason)


# --- Humans --------------------------------------------------------------------------


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["retry", "cancel"]
    comment: Comment | None = None
    # The split tasks shown as finished by cancelling this one, if any.
    also_finishes: list[uuid.UUID] = Field(default_factory=list, max_length=20)


class TaskText(BaseModel):
    title: str
    description: str
    feedback: str | None


class EscalatedTask(BaseModel):
    task_id: uuid.UUID
    status: str
    escalation: str
    failure_count: int
    manager_id: uuid.UUID | None
    assignee_name: str | None
    updated_at: datetime
    # Split tasks that cancelling this one would finish: their other subtasks are done.
    cancelling_also_finishes: list[uuid.UUID]
    # Untrusted text: to show as text only.
    written_by_an_agent: TaskText


def _info(db: Session, task: Task) -> EscalatedTask:
    return EscalatedTask(
        task_id=task.id,
        status=task.status,
        escalation=task.escalation,
        failure_count=task.failure_count,
        manager_id=task.manager_id,
        assignee_name=task.assignee_name,
        updated_at=task.updated_at,
        cancelling_also_finishes=(
            would_finish(db, task, "cancelled") if waits_for_humans(task) else []
        ),
        written_by_an_agent=TaskText(
            title=task.title, description=task.description, feedback=task.feedback
        ),
    )


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects/{project_id}/escalations")
    def waiting(access: CanRead, db: Db) -> list[EscalatedTask]:
        """The tasks that wait for a human's decision, oldest first."""
        tasks = db.scalars(
            select(Task)
            .where(
                Task.project_id == access.project.id,
                Task.status == "failed",
                Task.escalation == "human",
            )
            .order_by(Task.updated_at, Task.id)
            .limit(MAX_LISTED)
        )
        return [_info(db, task) for task in tasks]

    @router.post("/api/projects/{project_id}/escalations/{task_id}")
    def resolve(task_id: uuid.UUID, body: Resolution, access: CanDecide, db: Db) -> EscalatedTask:
        """Give the task one more round of attempts, or cancel it."""
        access = lock_access(db, access)
        task = db.scalar(
            select(Task)
            .where(Task.id == task_id, Task.project_id == access.project.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task is None:
            raise HTTPException(status_code=404, detail="No such task in this project.")
        if not waits_for_humans(task):
            raise HTTPException(status_code=409, detail="This task waits for no decision.")
        actor = Actor("operator", access.operator_id, access.operator_name)
        if body.decision == "retry":
            task.feedback = body.comment
            task.attempt_count = 0
            transition(db, task, "ready", actor, "retried_by_human")
        else:
            if body.also_finishes != would_finish(db, task, "cancelled"):
                raise HTTPException(
                    status_code=409,
                    detail="Cancelling would finish other tasks than shown: read it again.",
                )
            transition(db, task, "cancelled", actor, "cancelled_by_human")
            task.feedback = body.comment
        record_event(
            db,
            actor_type=actor.type,
            actor_id=actor.id,
            actor_name=actor.name,
            action="escalation.resolved",
            target=f"task:{task.id}",
            details={"decision": body.decision, "comment": body.comment},
            project_id=task.project_id,
        )
        notify(db, task.manager_id, f"Task {task.id}: a human decided: {body.decision}.")
        return _info(db, task)

    return router
