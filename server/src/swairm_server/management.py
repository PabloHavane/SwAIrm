"""What a director or a manager may do with its tasks and team (docs/coordination/management.md).

An agent manages a task when it is the task's manager, or, for a draft (a subtask not
published yet), when it manages the parent. Every function checks that scope itself and
answers ``NOT_FOUND`` outside it, so that an agent learns nothing about other teams'
tasks. The caller holds the audit chain's lock (``lock_chain``), taken before any task
row: the state read here cannot change until the transaction ends.
"""

import uuid
from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from swairm_server.approvals import may_request, open_approval, out_of_scope
from swairm_server.audit import record_event
from swairm_server.db.models import (
    Agent,
    Approval,
    Membership,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_server.deliveries import NotReady, accepted, judge, read_page
from swairm_server.direction import seat_of
from swairm_server.projects import allowed
from swairm_server.task_lifecycle import (
    HELD,
    MAX_OPEN_TASKS,
    WORK_RIGHT,
    Actor,
    escalate_task,
    has_open_subtasks,
    promote_ready,
    return_to_team,
    transition,
    waits_for_humans,
)
from swairm_shared.tools import (
    AssignTask,
    CreateSubtask,
    GetTask,
    ProposePlan,
    ProposeReorganization,
    ReadDeliverable,
    RequestApproval,
    ResolveFailure,
    ReviewDeliverable,
    Subtask,
)

CLOSED: Final = ("done", "cancelled")
# Statuses in which a task may be split or assigned: nobody works on it.
IDLE: Final = ("created", "ready")
# Provisional technical limits, against a runaway manager.
MAX_LISTED_TASKS: Final = 50
MAX_LISTED_REQUESTS: Final = 10
MAX_SUBTASKS: Final = 50
MAX_NESTING: Final = 5


class Refusal(Exception):
    """The call is not possible; the message is for the agent."""


HUMANS_DECIDE: Final = "This task was escalated to the humans: they decide what comes next."
NOT_FOUND: Final = "No such task among those you manage."


def _scope(places: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """The tasks managed from these places: published to one, or drafts under one of those."""
    parent = aliased(Task)
    return or_(
        Task.manager_id.in_(places),
        and_(
            Task.manager_id.is_(None),
            exists().where(parent.id == Task.parent_task_id, parent.manager_id.in_(places)),
        ),
    )


def _managed(db: Session, me: ProjectAgent, task_id: uuid.UUID) -> Task:
    task = db.scalar(
        select(Task)
        .where(Task.id == task_id, Task.project_id == me.project_id, _scope(seat_of(db, me).leads))
        .with_for_update(of=Task)
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise Refusal(NOT_FOUND)
    return task


def _reports(db: Session, me: ProjectAgent, places: Collection[uuid.UUID]) -> list[ProjectAgent]:
    return list(
        db.scalars(
            select(ProjectAgent)
            .where(ProjectAgent.project_id == me.project_id, ProjectAgent.reports_to_id.in_(places))
            .order_by(ProjectAgent.created_at, ProjectAgent.id)
        )
    )


# --- Reading -------------------------------------------------------------------------


def get_team(db: Session, me: ProjectAgent) -> dict[str, Any]:
    leads = seat_of(db, me).leads
    busy = set(
        db.scalars(
            select(Task.assignee_id).where(Task.project_id == me.project_id, Task.status.in_(HELD))
        )
    )
    tasks = db.scalars(
        select(Task)
        .where(
            Task.project_id == me.project_id,
            Task.status.not_in(CLOSED),
            _scope(leads),
        )
        .order_by(Task.created_at, Task.id)
        .limit(MAX_LISTED_TASKS + 1)
    ).all()
    requests = db.scalars(
        select(Approval)
        .where(Approval.project_id == me.project_id, Approval.requested_by_id == me.id)
        .order_by(Approval.requested_at.desc(), Approval.id)
        .limit(MAX_LISTED_REQUESTS)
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
            for report in _reports(db, me, leads)
        ],
        "tasks": [
            {
                "task_id": str(task.id),
                "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
                "status": task.status,
                "published": task.manager_id is not None,
                "assignee_name": task.assignee_name,
                "failure_count": task.failure_count,
                "escalation": task.escalation,
                "written_by_another_agent": {"title": task.title},
            }
            for task in tasks[:MAX_LISTED_TASKS]
        ],
        "tasks_truncated": len(tasks) > MAX_LISTED_TASKS,
        "my_requests": [
            {
                "approval_id": str(request.id),
                "kind": request.kind,
                "task_id": str(request.task_id) if request.task_id else None,
                "decision": request.decision,
                "written_by_an_operator": {"comment": request.comment},
            }
            for request in requests
        ],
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
            "escalation": task.escalation,
            "deliverable_ref": task.deliverable_ref,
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


def _check_independent(me: ProjectAgent, task: Task) -> None:
    """An interim acting from the director's place does not settle the failure of a task
    that it worked on, or that was escalated from its own place."""
    if task.manager_id != me.id and me.id in (task.escalated_from_id, task.assignee_id):
        raise Refusal(
            "This failure is yours or was escalated from you: another agent settles it."
            " Use resolve_failure with escalate to hand it to the humans."
        )


def _failures_behind(db: Session, parent: Task) -> int:
    """The count a new subtask starts from: its parent's, or that of a sibling that failed
    and is not settled. A split does not start a fresh count (ADR 0007)."""
    failed = db.scalar(
        select(func.max(Task.failure_count)).where(
            Task.parent_task_id == parent.id, Task.status == "failed"
        )
    )
    return max(parent.failure_count, failed or 0)


def _create(db: Session, parent: Task, subtask: Subtask | CreateSubtask, actor: Actor) -> Task:
    task = Task(
        project_id=parent.project_id,
        parent_task_id=parent.id,
        title=subtask.title,
        description=subtask.description,
        failure_count=_failures_behind(db, parent),
        # Nor lowers a flag: sensitivity can only be raised (ADR 0006).
        requires_human_approval=parent.requires_human_approval,
        escalation=parent.escalation,
        escalated_from_id=parent.escalated_from_id,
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
    if waits_for_humans(parent):
        raise Refusal(HUMANS_DECIDE)
    if parent.status not in (*IDLE, "failed"):
        raise Refusal(f"A task {parent.status} cannot be split.")
    if parent.status == "failed":
        _check_independent(me, parent)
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
    # The place it is managed from: the acting interim has two, each with its team.
    place = task.manager_id
    if place is None:
        place = db.scalar(select(Task.manager_id).where(Task.id == task.parent_task_id))
    if place is None:
        raise Refusal(NOT_FOUND)
    reports = _reports(db, me, (place,))
    project = db.get_one(Project, me.project_id)
    if len(reports) > project.max_direct_reports:
        raise Refusal("Your team is larger than the project allows: ask for a reorganization.")
    manager, reserved = db.get_one(ProjectAgent, place), None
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


def _in_review(db: Session, me: ProjectAgent, task_id: uuid.UUID) -> Task:
    """A deliverable this agent may review."""
    task = _managed(db, me, task_id)
    if task.status != "in_review":
        raise Refusal(f"This task is {task.status}, not in_review.")
    author = db.get(ProjectAgent, task.assignee_id) if task.assignee_id else None
    if author is None or author.agent_id == me.agent_id:
        # Forbidden, whoever approves (ADR 0006).
        raise Refusal("An agent cannot review its own work.")
    return task


def _hold(
    db: Session,
    me: ProjectAgent,
    actor: Actor,
    task: Task,
    verdict: tuple[list[str], dict[str, Any]],
    why: str | None,
    flagged: bool = False,
) -> Approval:
    """Hold a deliverable until a human decides on this very commit."""
    if task.deliverable_ref is None:
        raise Refusal("The server does not know this work's commit: return it to your team.")
    rules, analysis = verdict
    if flagged:
        rules = [*(rule for rule in rules if rule != "flag"), "flag"]
        analysis = {**analysis, "flagged_by_reviewer": True}
    task.requires_human_approval = True
    transition(
        db,
        task,
        "awaiting_approval",
        actor,
        "flagged_by_reviewer" if flagged else "accepted_sensitive",
    )
    return open_approval(
        db,
        me,
        actor,
        kind="sensitive_action",
        task_id=task.id,
        commit_sha=task.deliverable_ref,
        matched_rules=rules,
        analysis=analysis,
        justification=why,
    )


def _judged(db: Session, me: ProjectAgent, task: Task) -> tuple[list[str], dict[str, Any]]:
    try:
        return judge(db, me, task)
    except NotReady as error:
        raise Refusal(str(error)) from None


def read_deliverable(db: Session, me: ProjectAgent, arguments: ReadDeliverable) -> dict[str, Any]:
    task = _managed(db, me, arguments.task_id)
    if task.status not in ("in_review", "awaiting_approval", "merging", "done"):
        raise Refusal(f"This task is {task.status}: it has no submitted work.")
    try:
        return read_page(db, task, arguments.page)
    except NotReady as error:
        raise Refusal(str(error)) from None


def review_deliverable(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ReviewDeliverable
) -> dict[str, Any]:
    task = _in_review(db, me, arguments.task_id)
    _comment(db, task, actor, "task.review_commented", arguments.comment)
    if arguments.decision == "return":
        return_to_team(db, task, actor)
        return {"task_id": str(task.id), "status": task.status}
    verdict = _judged(db, me, task)
    if not verdict[0]:
        accepted(db, task, me.id, actor)
        return {"task_id": str(task.id), "status": task.status}
    approval = _hold(db, me, actor, task, verdict, arguments.comment)
    return {"task_id": str(task.id), "status": task.status, "approval_id": str(approval.id)}


def resolve_failure(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ResolveFailure
) -> dict[str, Any]:
    task = _managed(db, me, arguments.task_id)
    if task.status != "failed":
        raise Refusal(f"This task is {task.status}, not failed.")
    if waits_for_humans(task):
        raise Refusal(HUMANS_DECIDE)
    if has_open_subtasks(db, task):
        raise Refusal("This task is split already: its subtasks decide.")
    if arguments.decision != "escalate":
        _check_independent(me, task)
    created: list[Task] = []
    _comment(db, task, actor, "task.failure_commented", arguments.comment)
    if arguments.decision == "retry":
        # A new round of max_attempts; failure_count keeps the history (ADR 0007).
        task.attempt_count = 0
        # The next worker reads this decision's comment, never an older one, which may have
        # been written for a superior.
        task.feedback = arguments.comment
        transition(db, task, "ready", actor, "retried")
    elif arguments.decision == "split":
        _check_room(db, task, len(arguments.subtasks))
        created = [_create(db, task, subtask, actor) for subtask in arguments.subtasks]
    else:
        # One agent level at most, then humans (ADR 0007).
        escalate_task(db, task, "superior" if task.escalation == "none" else "human", actor)
    return {
        "task_id": str(task.id),
        "status": task.status,
        "escalation": task.escalation,
        "subtasks": [str(subtask.id) for subtask in created],
    }


# --- Asking humans -------------------------------------------------------------------


def _may_request(db: Session, me: ProjectAgent, kind: str) -> None:
    if (problem := may_request(db, me, kind)) is not None:
        raise Refusal(problem)


def _none_pending(db: Session, me: ProjectAgent, kind: str) -> None:
    """One request of a kind waits at a time: per project for the director's, per agent for
    a reorganization, so that a manager cannot block the others."""
    waiting = exists().where(
        Approval.project_id == me.project_id,
        Approval.kind == kind,
        Approval.decision == "pending",
    )
    if kind == "reorganization":
        waiting = waiting.where(Approval.requested_by_id == me.id)
    if db.scalar(select(waiting)):
        raise Refusal(f"A request of kind {kind} is already waiting for a human's decision.")


def propose_plan(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ProposePlan
) -> dict[str, Any]:
    _may_request(db, me, "plan")
    _none_pending(db, me, "plan")
    approval = open_approval(
        db,
        me,
        actor,
        kind="plan",
        justification=arguments.summary,
        payload=arguments.model_dump(mode="json"),
    )
    return {"approval_id": str(approval.id), "decision": "pending"}


def propose_reorganization(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ProposeReorganization
) -> dict[str, Any]:
    _may_request(db, me, "reorganization")
    _none_pending(db, me, "reorganization")
    if (problem := out_of_scope(db, me, arguments.changes)) is not None:
        raise Refusal(problem)
    promoted = [c.project_agent_id for c in arguments.changes if c.agent_role == "manager"]
    without_consent = [
        str(member)
        for member in db.scalars(
            select(ProjectAgent.id)
            .where(ProjectAgent.id.in_(promoted), ProjectAgent.manager_consent_at.is_(None))
            .order_by(ProjectAgent.id)
        )
    ]
    approval = open_approval(
        db,
        me,
        actor,
        kind="reorganization",
        justification=arguments.justification,
        payload=arguments.model_dump(mode="json"),
    )
    return {
        "approval_id": str(approval.id),
        "decision": "pending",
        "waiting_for_their_operators_consent": without_consent,
    }


def request_approval(
    db: Session, me: ProjectAgent, actor: Actor, arguments: RequestApproval
) -> dict[str, Any]:
    if arguments.task_id is not None:
        # Raises the scrutiny of work this agent reviews anyway: no further right needed.
        task = _in_review(db, me, arguments.task_id)
        verdict = _judged(db, me, task)
        approval = _hold(db, me, actor, task, verdict, arguments.justification, flagged=True)
    else:
        _may_request(db, me, "merge_main")
        _none_pending(db, me, "merge_main")
        approval = open_approval(
            db,
            me,
            actor,
            kind="merge_main",
            commit_sha=arguments.commit_sha,
            justification=arguments.justification,
        )
    return {"approval_id": str(approval.id), "decision": "pending"}
