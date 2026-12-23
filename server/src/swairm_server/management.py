"""What a director or a manager may do with its tasks and its team (docs/management.md).

An agent manages a task when it is the task's manager, or, for a draft (a subtask not
published yet), when it manages the parent. Every function checks that scope itself and
answers ``NOT_FOUND`` outside it, so that an agent learns nothing about other teams'
tasks. The caller holds the audit chain's lock (``lock_chain``), taken before any task
row: the state read here cannot change until the transaction ends.
"""

import uuid
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from swairm_server.audit import record_event
from swairm_server.db.models import Agent, Membership, Project, ProjectAgent, Task, TaskDependency
from swairm_server.projects import allowed
from swairm_server.task_lifecycle import (
    HELD,
    WORK_RIGHT,
    Actor,
    has_open_subtasks,
    promote_ready,
    return_to_team,
    transition,
)
from swairm_shared.tools import (
    AssignTask,
    CreateSubtask,
    GetTask,
    ResolveFailure,
    ReviewDeliverable,
    Subtask,
)

CLOSED: Final = ("done", "cancelled")
# Statuses in which a task may be split or assigned: nobody works on it.
IDLE: Final = ("created", "ready")
# Provisional technical limits, against a runaway manager.
MAX_LISTED_TASKS: Final = 50
MAX_SUBTASKS: Final = 50
MAX_NESTING: Final = 5
MAX_OPEN_TASKS: Final = 500


class Refusal(Exception):
    """The call is not possible; the message is for the agent."""


NOT_FOUND: Final = "No such task among those you manage."


def _scope(manager_id: uuid.UUID) -> ColumnElement[bool]:
    """The tasks ``manager_id`` manages: published to it, or drafts under one of them."""
    parent = aliased(Task)
    return or_(
        Task.manager_id == manager_id,
        and_(
            Task.manager_id.is_(None),
            exists().where(parent.id == Task.parent_task_id, parent.manager_id == manager_id),
        ),
    )


def _managed(db: Session, me: ProjectAgent, task_id: uuid.UUID) -> Task:
    task = db.scalar(
        select(Task)
        .where(Task.id == task_id, Task.project_id == me.project_id, _scope(me.id))
        .with_for_update(of=Task)
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise Refusal(NOT_FOUND)
    return task


def _reports(db: Session, me: ProjectAgent) -> list[ProjectAgent]:
    return list(
        db.scalars(
            select(ProjectAgent)
            .where(ProjectAgent.project_id == me.project_id, ProjectAgent.reports_to_id == me.id)
            .order_by(ProjectAgent.created_at, ProjectAgent.id)
        )
    )


# --- Reading -------------------------------------------------------------------------


def get_team(db: Session, me: ProjectAgent) -> dict[str, Any]:
    busy = set(
        db.scalars(
            select(Task.assignee_id).where(Task.project_id == me.project_id, Task.status.in_(HELD))
        )
    )
    tasks = db.scalars(
        select(Task)
        .where(Task.project_id == me.project_id, Task.status.not_in(CLOSED), _scope(me.id))
        .order_by(Task.created_at, Task.id)
        .limit(MAX_LISTED_TASKS + 1)
    ).all()
    return {
        "reports": [
            {
                "project_agent_id": str(report.id),
                "agent_name": report.agent_name,
                "agent_role": report.agent_role,
                "domain": report.domain,
                "working": report.id in busy,
            }
            for report in _reports(db, me)
        ],
        "tasks": [
            {
                "task_id": str(task.id),
                "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
                "status": task.status,
                "published": task.manager_id is not None,
                "assignee_name": task.assignee_name,
                "failure_count": task.failure_count,
                "written_by_another_agent": {"title": task.title},
            }
            for task in tasks[:MAX_LISTED_TASKS]
        ],
        "tasks_truncated": len(tasks) > MAX_LISTED_TASKS,
    }


def get_task(db: Session, me: ProjectAgent, arguments: GetTask) -> dict[str, Any]:
    task = _managed(db, me, arguments.task_id)
    depends_on = db.scalars(
        select(TaskDependency.depends_on_task_id)
        .where(TaskDependency.task_id == task.id)
        .order_by(TaskDependency.depends_on_task_id)
    )
    subtasks = db.execute(
        select(Task.id, Task.status)
        .where(Task.parent_task_id == task.id)
        .order_by(Task.created_at, Task.id)
    ).all()
    return {
        "task": {
            "task_id": str(task.id),
            "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
            "status": task.status,
            "published": task.manager_id is not None,
            "assignee_name": task.assignee_name,
            "reserved_for_id": str(task.reserved_for_id) if task.reserved_for_id else None,
            "attempt_count": task.attempt_count,
            "failure_count": task.failure_count,
            "depends_on": [str(dependency) for dependency in depends_on],
            "subtasks": [{"task_id": str(i), "status": status} for i, status in subtasks],
            "written_by_another_agent": {
                "title": task.title,
                "description": task.description,
                "feedback": task.feedback,
            },
        }
    }


# --- Creating and assigning ----------------------------------------------------------


def _check_room(db: Session, parent: Task, wanted: int) -> None:
    children = db.scalar(select(func.count()).where(Task.parent_task_id == parent.id)) or 0
    if children + wanted > MAX_SUBTASKS:
        raise Refusal(f"A task has at most {MAX_SUBTASKS} subtasks.")
    still_open = db.scalar(
        select(func.count()).where(Task.project_id == parent.project_id, Task.status.not_in(CLOSED))
    )
    if (still_open or 0) + wanted > MAX_OPEN_TASKS:
        raise Refusal("The project has too many open tasks.")
    depth, ancestor = 1, parent
    while ancestor.parent_task_id is not None:
        depth += 1
        if depth >= MAX_NESTING:
            raise Refusal(f"Tasks are nested at most {MAX_NESTING} levels deep.")
        ancestor = db.get_one(Task, ancestor.parent_task_id)


def _create(db: Session, parent: Task, subtask: Subtask | CreateSubtask, actor: Actor) -> Task:
    task = Task(
        project_id=parent.project_id,
        parent_task_id=parent.id,
        title=subtask.title,
        description=subtask.description,
        # A split does not start a fresh count (ADR 0007).
        failure_count=parent.failure_count,
    )
    db.add(task)
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="task.created",
        target=f"task:{task.id}",
        details={"parent": str(parent.id)},
        project_id=task.project_id,
    )
    return task


def create_subtask(
    db: Session, me: ProjectAgent, actor: Actor, arguments: CreateSubtask
) -> dict[str, Any]:
    parent = _managed(db, me, arguments.parent_task_id)
    if parent.manager_id is None:
        raise Refusal("The parent is a draft: publish it with assign_task first.")
    if parent.status not in (*IDLE, "failed"):
        raise Refusal(f"A task {parent.status} cannot be split.")
    _check_room(db, parent, 1)
    depends_on = set(arguments.depends_on)
    if depends_on:
        # Siblings that exist already: a new task cannot close a dependency cycle.
        siblings = db.scalars(
            select(Task.id).where(
                Task.id.in_(depends_on),
                Task.parent_task_id == parent.id,
                Task.status != "cancelled",
            )
        ).all()
        if set(siblings) != depends_on:
            raise Refusal("depends_on may only name other subtasks of the same parent.")
    task = _create(db, parent, arguments, actor)
    for dependency in sorted(depends_on):
        db.add(
            TaskDependency(
                project_id=task.project_id, task_id=task.id, depends_on_task_id=dependency
            )
        )
    db.flush()
    return {"task_id": str(task.id), "status": task.status, "published": False}


def assign_task(
    db: Session, me: ProjectAgent, actor: Actor, arguments: AssignTask
) -> dict[str, Any]:
    task = _managed(db, me, arguments.task_id)
    if task.status not in IDLE:
        raise Refusal(f"A task {task.status} cannot be assigned.")
    if has_open_subtasks(db, task):
        raise Refusal("This task is split: assign its subtasks.")
    reports = _reports(db, me)
    project = db.get_one(Project, me.project_id)
    if len(reports) > project.max_direct_reports:
        raise Refusal("Your team is larger than the project allows: ask for a reorganization.")
    manager, reserved = me, None
    if arguments.assign_to is not None:
        target = next((r for r in reports if r.id == arguments.assign_to), None)
        if target is None:
            raise Refusal("assign_to is not one of your direct reports.")
        role = db.scalar(
            select(Membership.role)
            .join(Agent, Agent.operator_id == Membership.operator_id)
            .where(Agent.id == target.agent_id, Membership.project_id == me.project_id)
        )
        if not allowed(role, WORK_RIGHT):
            raise Refusal("This agent's operator may not work on the project's tasks.")
        if target.agent_role == "worker":
            reserved = target
        else:
            manager = target
    task.manager_id = manager.id
    task.reserved_for_id = reserved.id if reserved else None
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="task.published",
        target=f"task:{task.id}",
        details={
            "manager": manager.agent_name,
            "reserved_for": reserved.agent_name if reserved else "team",
        },
        project_id=task.project_id,
    )
    promote_ready(db, [task.project_id])
    return {"task_id": str(task.id), "status": task.status, "manager_name": manager.agent_name}


# --- Reviewing and resolving ---------------------------------------------------------


def _comment(db: Session, task: Task, actor: Actor, action: str, comment: str | None) -> None:
    """Keep the manager's words with the task, and in the audit log: untrusted text."""
    if comment is None:
        return
    task.feedback = comment
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action=action,
        target=f"task:{task.id}",
        details={"message": comment},
        project_id=task.project_id,
    )


def review_deliverable(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ReviewDeliverable
) -> dict[str, Any]:
    task = _managed(db, me, arguments.task_id)
    if task.status != "in_review":
        raise Refusal(f"This task is {task.status}, not in_review.")
    author = db.get(ProjectAgent, task.assignee_id) if task.assignee_id else None
    if author is None or author.agent_id == me.agent_id:
        # Forbidden, whoever approves (ADR 0006).
        raise Refusal("An agent cannot review its own work.")
    _comment(db, task, actor, "task.review_commented", arguments.comment)
    if arguments.decision == "return":
        return_to_team(db, task, actor)
    else:
        # The server cannot analyse a deliverable before the forge connector (#32). One
        # that is not analysed is sensitive (rule S7): a human approves it.
        task.requires_human_approval = True
        transition(db, task, "awaiting_approval", actor, "accepted_not_analysed")
    return {"task_id": str(task.id), "status": task.status}


def resolve_failure(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ResolveFailure
) -> dict[str, Any]:
    task = _managed(db, me, arguments.task_id)
    if task.status != "failed":
        raise Refusal(f"This task is {task.status}, not failed.")
    if has_open_subtasks(db, task):
        raise Refusal("This task is split already: its subtasks decide.")
    created: list[Task] = []
    if arguments.decision == "escalate" and me.reports_to_id is None:
        raise Refusal("You have no superior: ask your operator to decide.")
    _comment(db, task, actor, "task.failure_commented", arguments.comment)
    if arguments.decision == "retry":
        # A new round of max_attempts; failure_count keeps the history (ADR 0007).
        task.attempt_count = 0
        transition(db, task, "ready", actor, "retried")
    elif arguments.decision == "split":
        _check_room(db, task, len(arguments.subtasks))
        created = [_create(db, task, subtask, actor) for subtask in arguments.subtasks]
    else:
        task.manager_id, task.reserved_for_id = me.reports_to_id, None
        db.flush()
        record_event(
            db,
            actor_type=actor.type,
            actor_id=actor.id,
            actor_name=actor.name,
            action="task.handed_over",
            target=f"task:{task.id}",
            details={"to": str(me.reports_to_id)},
            project_id=task.project_id,
        )
    return {
        "task_id": str(task.id),
        "status": task.status,
        "subtasks": [str(subtask.id) for subtask in created],
    }
