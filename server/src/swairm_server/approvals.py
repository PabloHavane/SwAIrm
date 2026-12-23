"""Decisions for humans: requested by agents, taken by operators (docs/coordination/approvals.md).

An approval row is a request. Nothing it describes happens while it is ``pending``, however
long that lasts. ``_decide`` is the only code that settles one: it takes the audit chain's
lock, reads the caller's role again, checks that this human may take this decision, and only
then executes exactly what was shown to them, in the same transaction. Any doubt is a refusal.

Agents never reach these routes: they need an operator's session.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from swairm_server.agents import SUPERIORS, find_agent, place_agent
from swairm_server.audit import record_event
from swairm_server.auth import Db
from swairm_server.db.models import (
    Agent,
    Approval,
    Membership,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_server.deliveries import NotReady, accepted, merges
from swairm_server.direction import seat_of
from swairm_server.projects import RIGHTS, Permission, ProjectAccess, allowed, lock_access
from swairm_server.task_lifecycle import (
    MAX_OPEN_TASKS,
    Actor,
    promote_ready,
    return_to_team,
    would_finish,
)
from swairm_server.wakes import notify
from swairm_shared.tools import (
    MAX_CHART_CHANGES,
    ChartChange,
    Comment,
    ProposePlan,
    ProposeReorganization,
)

MAX_LISTED: Final = 100

CanRead = Annotated[ProjectAccess, Depends(Permission("approvals.read"))]
CanDecide = Annotated[ProjectAccess, Depends(Permission("approvals.decide"))]


class Place(BaseModel):
    """An agent's place in the chart. The superior comes with its id and its operator, so
    that a human knows whose agent it is."""

    agent_role: str
    superior_id: uuid.UUID | None
    superior_name: str | None
    superior_operator: str | None
    domain: str | None


class PlacementChange(BaseModel):
    """One change of a reorganization, as the server knows the agents: the ids an agent
    writes in its request say nothing to a human."""

    project_agent_id: uuid.UUID
    agent_name: str
    operator_name: str
    current: Place
    new: Place


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    # The commit shown to the human, when the request has one: the decision is about it.
    commit_sha: str | None = Field(default=None, max_length=64)
    # The split tasks shown as finished by this approval (``also_finishes``), if any.
    also_finishes: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    # The changes shown for a reorganization (``placements``), if it is one.
    placements: list[PlacementChange] | None = Field(default=None, max_length=MAX_CHART_CHANGES)
    comment: Comment | None = None

    @model_validator(mode="after")
    def _say_why(self) -> Decision:
        if self.decision == "reject" and self.comment is None:
            raise ValueError("a comment is required to reject")
        return self


class WrittenByAnAgent(BaseModel):
    """Untrusted text, to show as such, apart from what the server says."""

    justification: str | None
    payload: dict[str, Any] | None


class ApprovalInfo(BaseModel):
    id: uuid.UUID
    kind: str
    decision: str
    requested_by_id: uuid.UUID
    requested_by_name: str
    requested_at: datetime
    task_id: uuid.UUID | None
    commit_sha: str | None
    matched_rules: list[str]
    decided_by_name: str | None
    decided_at: datetime | None
    comment: str | None
    # For a plan: when a maintainer may decide in the director's operator's place.
    takeover_at: datetime | None
    # Why this caller is not the one to approve it now; null if they are, or if it is
    # settled. Approving may still answer 409, for reasons that concern the request itself.
    you_may_not_approve: str | None


class ApprovalDetail(ApprovalInfo):
    analysis: dict[str, Any] | None
    # For sensitive work: whether the server merges it once approved; null for the rest.
    approving_merges: bool | None
    # Split tasks that approving this work would also finish, with no review of their own.
    also_finishes: list[uuid.UUID]
    # What a pending reorganization changes, by name; null if one of its agents is unknown.
    placements: list[PlacementChange] | None
    written_by_an_agent: WrittenByAnAgent


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=409, detail=detail)


# --- Requesting ----------------------------------------------------------------------


def open_approval(db: Session, me: ProjectAgent, actor: Actor, **values: Any) -> Approval:
    """Record a pending request, and audit it. The caller checked the agent's rights."""
    approval = Approval(
        project_id=me.project_id, requested_by_id=me.id, requested_by_name=me.agent_name, **values
    )
    db.add(approval)
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="approval.requested",
        target=f"approval:{approval.id}",
        details=_facts(approval),
        project_id=approval.project_id,
    )
    return approval


def _facts(approval: Approval) -> dict[str, Any]:
    return {
        "kind": approval.kind,
        "task": str(approval.task_id) if approval.task_id else None,
        "commit_sha": approval.commit_sha,
        "matched_rules": list(approval.matched_rules or []),
    }


def may_request(db: Session, requester: ProjectAgent, kind: str) -> str | None:
    """Why this agent may not ask for ``kind`` now, or None: an agent never has more rights
    than its operator, so it asks only for what the operator's role allows them to decide.

    Checked when it asks, and again when a human approves: both may have changed."""
    roles = SUPERIORS if kind == "reorganization" else frozenset({"director"})
    if seat_of(db, requester).agent_role not in roles:
        return "Only the director may ask for this."
    role = db.scalar(
        select(Membership.role)
        .join(Agent, Agent.operator_id == Membership.operator_id)
        .where(Agent.id == requester.agent_id, Membership.project_id == requester.project_id)
    )
    if not allowed(role, "approvals.request"):
        return "The operator's role does not allow this: the superior may ask."
    return None


def _team_below(db: Session, requester: ProjectAgent) -> set[uuid.UUID]:
    """The agents under ``requester``, at every level."""
    rows = db.execute(
        select(ProjectAgent.id, ProjectAgent.reports_to_id).where(
            ProjectAgent.project_id == requester.project_id
        )
    ).all()
    seat = seat_of(db, requester)
    if seat.agent_role == "director":
        # The director proposes for the whole project, a manager for its own team. Its
        # interim changes neither the director's place nor its own.
        return {agent for agent, _ in rows} - set(seat.leads)
    below: set[uuid.UUID] = set()
    level = {requester.id}
    while level := {agent for agent, boss in rows if boss in level} - below - {requester.id}:
        below |= level
    return below


def out_of_scope(db: Session, requester: ProjectAgent, changes: list[ChartChange]) -> str | None:
    """Why the requester may not propose these changes now, or None."""
    team = _team_below(db, requester)
    if any(change.project_agent_id not in team for change in changes):
        return "Changes are for agents of the requester's own team."
    if any(change.reports_to not in team | set(seat_of(db, requester).leads) for change in changes):
        return "reports_to must be the requester or an agent of its team."
    return None


# --- Who may decide ------------------------------------------------------------------


def _operator_of(db: Session, project_agent_id: uuid.UUID) -> uuid.UUID | None:
    return db.scalar(
        select(Agent.operator_id)
        .join(ProjectAgent, ProjectAgent.agent_id == Agent.id)
        .where(ProjectAgent.id == project_agent_id)
    )


def _basis(
    db: Session, access: ProjectAccess, approval: Approval, approving: bool
) -> tuple[str | None, str]:
    """On what ground this owner or maintainer may decide (for the audit log), or None and
    the reason why not. Their role allows ``approvals.decide`` already."""
    if approval.kind == "plan":
        if _operator_of(db, approval.requested_by_id) == access.operator_id:
            return "director_operator", ""
        if access.role == "owner":
            return "owner", ""
        if datetime.now(UTC) >= approval.requested_at + access.project.approval_timeout:
            return "takeover_after_timeout", ""
        return None, "The director's operator or an owner decides until the timeout."
    if approval.kind == "sensitive_action" and approving:
        author = db.scalar(select(Task.assignee_id).where(Task.id == approval.task_id))
        operator = _operator_of(db, author) if author is not None else None
        if operator is None:
            return None, "The author of this work is unknown."
        if operator == access.operator_id:
            others = exists().where(
                Membership.project_id == access.project.id,
                Membership.operator_id != access.operator_id,
                Membership.role.in_(sorted(RIGHTS["approvals.decide"])),
            )
            if db.scalar(select(others)):
                return None, "Another owner or maintainer approves your own agent's work."
            return "only_approver", ""
    return "role", ""


# --- Executing an approved request ---------------------------------------------------


def _execute_plan(db: Session, project: Project, approval: Approval, actor: Actor) -> None:
    """Create the plan's tasks, published to the director. An interim's plan goes to the
    director's place too, which stays when the interim leaves."""
    plan = ProposePlan.model_validate(approval.payload)
    requester, _ = find_agent(db, project.id, approval.requested_by_id)
    chair = seat_of(db, requester).chair
    still_open = db.scalar(
        select(func.count()).where(
            Task.project_id == project.id, Task.status.not_in(("done", "cancelled"))
        )
    )
    if (still_open or 0) + len(plan.tasks) > MAX_OPEN_TASKS:
        raise _conflict("The project has too many open tasks.")
    created: dict[str, uuid.UUID] = {}
    for planned in plan.tasks:
        task = Task(
            project_id=project.id,
            title=planned.title,
            description=planned.description,
            manager_id=chair,
        )
        db.add(task)
        db.flush()
        created[planned.key] = task.id
        for key in planned.depends_on:
            db.add(
                TaskDependency(
                    project_id=project.id, task_id=task.id, depends_on_task_id=created[key]
                )
            )
        db.flush()
        record_event(
            db,
            actor_type=actor.type,
            actor_id=actor.id,
            actor_name=actor.name,
            action="task.created",
            target=f"task:{task.id}",
            details={"approval": str(approval.id), "key": planned.key},
            project_id=project.id,
        )
    promote_ready(db, [project.id])


def _execute_reorganization(
    db: Session, project: Project, approval: Approval, actor: Actor
) -> None:
    """Apply the changes in order, under the same rules as a human's own placement: the
    operator of an agent promoted to manager must have consented (docs/coordination/agents.md)."""
    changes = ProposeReorganization.model_validate(approval.payload).changes
    requester, _ = find_agent(db, project.id, approval.requested_by_id)
    if (problem := out_of_scope(db, requester, changes)) is not None:
        raise _conflict(f"This request no longer holds. {problem}")
    for change in changes:
        placed = find_agent(db, project.id, change.project_agent_id)
        if placed[0].agent_role == "director":
            raise _conflict("Only the lead owner changes the director's place.")
        place_agent(
            db, project, placed, (change.agent_role, change.reports_to, change.domain), actor
        )


def _held_task(db: Session, approval: Approval) -> Task | None:
    """The task, if it still waits for this decision, on this very commit."""
    task = db.scalar(
        select(Task)
        .where(Task.id == approval.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        task is None
        or task.status != "awaiting_approval"
        or task.deliverable_ref != approval.commit_sha
    ):
        return None
    return task


def _execute(db: Session, project: Project, approval: Approval, actor: Actor) -> None:
    if approval.kind != "sensitive_action":
        requester, _ = find_agent(db, project.id, approval.requested_by_id)
        if (problem := may_request(db, requester, approval.kind)) is not None:
            raise _conflict(f"This request no longer holds. {problem}")
    if approval.kind == "plan":
        _execute_plan(db, project, approval, actor)
    elif approval.kind == "reorganization":
        _execute_reorganization(db, project, approval, actor)
    elif approval.kind == "sensitive_action":
        task = _held_task(db, approval)
        if task is None:
            raise _conflict("The task no longer waits for this decision.")
        try:
            accepted(db, task, approval.requested_by_id, actor, "approved")
        except NotReady as error:
            raise _conflict(str(error)) from None
    elif approval.kind != "merge_main":
        raise _conflict("Unknown kind of approval.")
    # merge_main: the decision is recorded; a human merges on the forge (ADR 0003).


# --- Deciding ------------------------------------------------------------------------


def _decide(
    db: Session, access: ProjectAccess, approval_id: uuid.UUID, body: Decision
) -> tuple[ProjectAccess, Approval]:
    access = lock_access(db, access)
    project = access.project
    approval = _find(db, project.id, approval_id)
    if approval.decision != "pending":
        raise _conflict("This request is settled already.")
    if body.commit_sha != approval.commit_sha:
        raise _conflict("This request is about another commit: read it again.")
    approving = body.decision == "approve"
    basis, reason = _basis(db, access, approval, approving)
    if basis is None:
        raise HTTPException(status_code=403, detail=reason)
    actor = Actor("operator", access.operator_id, access.operator_name)
    if approving:
        if project.status != "active":
            raise _conflict("The project is not active.")
        if body.also_finishes != _also_finished(db, approval):
            raise _conflict("Approving would finish other tasks than shown: read it again.")
        if body.placements != _placements(db, approval):
            raise _conflict("The agents' places are not the ones shown: read it again.")
        try:
            _execute(db, project, approval, actor)
        except ValidationError:
            raise _conflict("The request is not valid: reject it.") from None
    elif approval.kind == "sensitive_action" and (task := _held_task(db, approval)) is not None:
        task.feedback = body.comment
        return_to_team(db, task, actor, "approval_rejected")
    approval.decision = "approved" if approving else "rejected"
    approval.decided_by_operator_id = access.operator_id
    approval.decided_by_name = access.operator_name
    approval.decided_at = datetime.now(UTC)
    approval.comment = body.comment
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action=f"approval.{approval.decision}",
        target=f"approval:{approval.id}",
        details={
            **_facts(approval),
            "basis": basis,
            "requested_by": approval.requested_by_name,
            "comment": body.comment,
        },
        project_id=project.id,
    )
    notify(
        db,
        approval.requested_by_id,
        f"Your request {approval.id} ({approval.kind}) was {approval.decision} by a human.",
    )
    return access, approval


# --- Routes --------------------------------------------------------------------------


def _find(db: Session, project_id: uuid.UUID, approval_id: uuid.UUID) -> Approval:
    approval = db.scalar(
        select(Approval)
        .where(Approval.id == approval_id, Approval.project_id == project_id)
        .execution_options(populate_existing=True)
    )
    if approval is None:
        raise HTTPException(status_code=404, detail="No such request in this project.")
    return approval


def _info(db: Session, access: ProjectAccess, approval: Approval) -> dict[str, Any]:
    pending = approval.decision == "pending"
    why_not = None
    if pending:
        if access.role not in RIGHTS["approvals.decide"]:
            why_not = "Your role does not allow this."
        else:
            why_not = _basis(db, access, approval, True)[1] or None
    return {
        **{
            name: getattr(approval, name)
            for name in ApprovalInfo.model_fields
            if name not in ("takeover_at", "you_may_not_approve")
        },
        "takeover_at": (
            approval.requested_at + access.project.approval_timeout
            if pending and approval.kind == "plan"
            else None
        ),
        "you_may_not_approve": why_not,
    }


def _also_finished(db: Session, approval: Approval) -> list[uuid.UUID]:
    """The split tasks that approving this work would finish too."""
    if approval.decision != "pending" or approval.kind != "sensitive_action":
        return []
    task = db.get(Task, approval.task_id)
    return would_finish(db, task, "done") if task is not None else []


def _placements(db: Session, approval: Approval) -> list[PlacementChange] | None:
    if approval.decision != "pending" or approval.kind != "reorganization":
        return None
    try:
        changes = ProposeReorganization.model_validate(approval.payload).changes
    except ValidationError:
        return None
    rows = db.execute(
        select(ProjectAgent, Agent.operator_name)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .where(ProjectAgent.project_id == approval.project_id)
    ).all()
    agents = {member.id: member for member, _ in rows}
    operators = {member.id: name for member, name in rows}
    if any(c.project_agent_id not in agents or c.reports_to not in agents for c in changes):
        return None

    def place(role: str, superior_id: uuid.UUID | None, domain: str | None) -> Place:
        return Place(
            agent_role=role,
            superior_id=superior_id,
            superior_name=agents[superior_id].agent_name if superior_id else None,
            superior_operator=operators[superior_id] if superior_id else None,
            domain=domain,
        )

    shown = []
    for change in changes:
        agent = agents[change.project_agent_id]
        shown.append(
            PlacementChange(
                project_agent_id=agent.id,
                agent_name=agent.agent_name,
                operator_name=operators[agent.id],
                current=place(agent.agent_role, agent.reports_to_id, agent.domain),
                new=place(change.agent_role, change.reports_to, change.domain),
            )
        )
    return shown


def _detail(db: Session, access: ProjectAccess, approval: Approval) -> ApprovalDetail:
    return ApprovalDetail(
        **_info(db, access, approval),
        analysis=approval.analysis,
        approving_merges=(
            merges(db, approval.project_id, approval.matched_rules)
            if approval.kind == "sensitive_action"
            else None
        ),
        also_finishes=_also_finished(db, approval),
        placements=_placements(db, approval),
        written_by_an_agent=WrittenByAnAgent(
            justification=approval.justification, payload=approval.payload
        ),
    )


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects/{project_id}/approvals")
    def list_approvals(
        access: CanRead,
        db: Db,
        decision: Annotated[
            Literal["pending", "approved", "rejected", "cancelled"], Query()
        ] = "pending",
    ) -> list[ApprovalInfo]:
        """Pending requests, oldest first; or settled ones, latest first."""
        order = (
            (Approval.requested_at, Approval.id)
            if decision == "pending"
            else (Approval.decided_at.desc(), Approval.id)
        )
        rows = db.scalars(
            select(Approval)
            .where(Approval.project_id == access.project.id, Approval.decision == decision)
            .order_by(*order)
            .limit(MAX_LISTED)
        ).all()
        return [ApprovalInfo(**_info(db, access, approval)) for approval in rows]

    @router.get("/api/projects/{project_id}/approvals/{approval_id}")
    def read(approval_id: uuid.UUID, access: CanRead, db: Db) -> ApprovalDetail:
        return _detail(db, access, _find(db, access.project.id, approval_id))

    @router.post("/api/projects/{project_id}/approvals/{approval_id}/decision")
    def decide(approval_id: uuid.UUID, body: Decision, access: CanDecide, db: Db) -> ApprovalDetail:
        """Approve, which executes the request, or reject. Final either way."""
        access, approval = _decide(db, access, approval_id, body)
        return _detail(db, access, approval)

    return router
