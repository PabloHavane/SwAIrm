"""Projects, members and human role rights.

See docs/coordination/projects.md and docs/concepts/governance.md.

Every route on a project declares the action it performs, and ``RIGHTS`` says
which human roles may perform it. An action missing from ``RIGHTS`` is refused
(deny by default), and a test fails if a project route declares no action.
Agents never reach these routes: they need an operator's session.
"""

import hashlib
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from swairm_server.audit import lock_chain, record_event
from swairm_server.auth import Db, Signed, normalize_email
from swairm_server.db.models import Agent, Membership, Operator, Project, ProjectAgent
from swairm_server.wakes import notify

Role = Literal["owner", "maintainer", "developer", "observer"]
EVERYONE: Final = frozenset({"owner", "maintainer", "developer", "observer"})

# Which human roles may perform each action on a project. Anything else is refused.
RIGHTS: Final[dict[str, frozenset[str]]] = {
    "project.read": EVERYONE,
    # An agent works on tasks only with its operator's right (docs/coordination/task-lifecycle.md).
    "task.work": frozenset({"owner", "maintainer", "developer"}),
    # Agents and the organization chart (docs/coordination/agents.md). Consent is further restricted
    # to the agent's operator, and the director to the lead owner, in the routes. Every
    # member may take their consent back; giving it needs ``task.work``.
    "agents.read": EVERYONE,
    "agents.attach": frozenset({"owner", "maintainer", "developer"}),
    "agents.consent": EVERYONE,
    "agents.place": frozenset({"owner", "maintainer"}),
    # Human approvals (docs/coordination/approvals.md). Who may decide on a plan, and on their own
    # agent's work, is further restricted there. An agent only requests what its
    # operator's role allows them to decide.
    "approvals.read": EVERYONE,
    "approvals.request": frozenset({"owner", "maintainer"}),
    "approvals.decide": frozenset({"owner", "maintainer"}),
    # The agents' messages and the director's logbook (docs/coordination/messaging.md).
    "messages.read": EVERYONE,
    # Tasks that failed too often and wait for a human (docs/coordination/escalations.md).
    "escalations.read": EVERYONE,
    "escalations.decide": frozenset({"owner", "maintainer"}),
    # Agents' work and the connected repository (docs/hosting/forge.md).
    "deliverables.read": EVERYONE,
    "project.set_patterns": frozenset({"owner", "maintainer"}),
    "members.read": EVERYONE,
    "members.invite": frozenset({"owner", "maintainer"}),
    "members.invite_owner": frozenset({"owner"}),
    "members.change_role": frozenset({"owner"}),
    "members.remove": frozenset({"owner"}),
    # Further restricted to the lead owner in the route.
    "project.set_interim": frozenset({"owner"}),
    "project.set_objective": frozenset({"owner"}),
}
# Roles whose agent may be the interim director (docs/concepts/governance.md).
INTERIM_ROLES: Final = frozenset({"owner", "maintainer"})

MAX_NAME_LENGTH = 200
MAX_OBJECTIVE_LENGTH = 10_000
MAX_WORKSPACE_REF_LENGTH = 500


def allowed(role: str | None, action: str) -> bool:
    """Deny by default: an unknown action, or no role, is refused."""
    return role is not None and role in RIGHTS.get(action, frozenset())


@dataclass
class ProjectAccess:
    project: Project
    role: str
    operator_id: uuid.UUID
    operator_name: str
    action: str


class Permission:
    """Dependency: the caller's role in the project allows ``action``.

    A non-member gets 404, as for an unknown project, so that projects are not
    revealed; a member without the right gets 403.
    """

    def __init__(self, action: str) -> None:
        if action not in RIGHTS:
            raise ValueError(f"no rule for action {action!r}")
        self.action = action

    def __call__(self, project_id: uuid.UUID, current: Signed, db: Db) -> ProjectAccess:
        row = db.execute(
            select(Project, Membership.role)
            .join(Membership, Membership.project_id == Project.id)
            .where(Project.id == project_id, Membership.operator_id == current.operator_id)
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Not Found")
        project, role = row
        if not allowed(role, self.action):
            raise HTTPException(status_code=403, detail="Your role does not allow this.")
        return ProjectAccess(project, role, current.operator_id, current.operator_name, self.action)


def lock_access(db: Session, access: ProjectAccess) -> ProjectAccess:
    """Take the audit chain's lock, then check the caller's right again.

    For every change to a project's people and agents. The lock serializes them, and the
    caller may have been demoted or removed, or the project changed, while waiting."""
    lock_chain(db)
    row = db.execute(
        select(Project, Membership.role)
        .join(Membership, Membership.project_id == Project.id)
        .where(Project.id == access.project.id, Membership.operator_id == access.operator_id)
        .execution_options(populate_existing=True)
    ).first()
    if row is None or not allowed(row[1], access.action):
        raise HTTPException(status_code=403, detail="Your role does not allow this.")
    return replace(access, project=row[0], role=row[1])


# One annotated type per action: a route parameter of this type enforces the action.
CanReadProject = Annotated[ProjectAccess, Depends(Permission("project.read"))]
CanReadMembers = Annotated[ProjectAccess, Depends(Permission("members.read"))]
CanInvite = Annotated[ProjectAccess, Depends(Permission("members.invite"))]
CanChangeRoles = Annotated[ProjectAccess, Depends(Permission("members.change_role"))]
CanRemoveMembers = Annotated[ProjectAccess, Depends(Permission("members.remove"))]
CanSetObjective = Annotated[ProjectAccess, Depends(Permission("project.set_objective"))]
CanSetInterim = Annotated[ProjectAccess, Depends(Permission("project.set_interim"))]


# --- Schemas -------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewProject(_Strict):
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_LENGTH)
    workspace_type: Literal["git"] = "git"
    workspace_ref: str = Field(min_length=1, max_length=MAX_WORKSPACE_REF_LENGTH)


class Invitation(_Strict):
    email: str = Field(min_length=3, max_length=254)
    role: Role


class RoleChange(_Strict):
    role: Role


class InterimChoice(_Strict):
    project_agent_id: uuid.UUID | None


class NewObjective(_Strict):
    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_LENGTH)


class ProjectInfo(BaseModel):
    id: uuid.UUID
    name: str
    objective: str
    workspace_type: str
    workspace_ref: str
    status: str
    lead_owner_id: uuid.UUID
    lead_owner_name: str
    interim_id: uuid.UUID | None
    # Who directs now: director, interim, or none (docs/coordination/direction.md).
    direction: str
    created_at: datetime
    role: str


class MemberInfo(BaseModel):
    operator_id: uuid.UUID
    operator_name: str
    role: str
    lead_owner: bool


def _project_info(project: Project, role: str) -> ProjectInfo:
    return ProjectInfo(
        id=project.id,
        name=project.name,
        objective=project.objective,
        workspace_type=project.workspace_type,
        workspace_ref=project.workspace_ref,
        status=project.status,
        lead_owner_id=project.lead_owner_id,
        lead_owner_name=project.lead_owner_name,
        interim_id=project.interim_id,
        direction=project.direction,
        created_at=project.created_at,
        role=role,
    )


def _clean(text: str, what: str) -> str:
    """Strip; refuse empty text and control characters other than newlines and tabs."""
    text = text.strip()
    if not text or any(ord(char) < 32 and char not in "\n\t" for char in text):
        raise HTTPException(status_code=422, detail=f"Invalid {what}.")
    return text


def _audit(db: Session, access: ProjectAccess, action: str, target: str, **details: str) -> None:
    record_event(
        db,
        actor_type="operator",
        actor_id=access.operator_id,
        actor_name=access.operator_name,
        action=action,
        target=target,
        details=details or None,
        project_id=access.project.id,
    )


def _member(db: Session, project_id: uuid.UUID, operator_id: uuid.UUID) -> Membership:
    member = db.scalar(
        select(Membership)
        .where(Membership.project_id == project_id, Membership.operator_id == operator_id)
        .with_for_update()
    )
    if member is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return member


def _is_interim_of(db: Session, project: Project, operator_id: uuid.UUID) -> bool:
    """Whether the project's interim director is an agent of this operator.

    Read by a fresh statement, after the member's row is locked, so that a designation
    committed meanwhile is seen.
    """
    owner = db.scalar(
        select(Agent.operator_id)
        .join(ProjectAgent, ProjectAgent.agent_id == Agent.id)
        .join(Project, Project.interim_id == ProjectAgent.id)
        .where(Project.id == project.id)
    )
    return owner == operator_id


# --- Routes --------------------------------------------------------------------------


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/projects")

    @router.post("", status_code=201)
    def create(body: NewProject, current: Signed, db: Db) -> ProjectInfo:
        """Any signed-in operator may create a project; they become its lead owner."""
        project = Project(
            name=_clean(body.name, "name"),
            objective=_clean(body.objective, "objective"),
            workspace_type=body.workspace_type,
            workspace_ref=_clean(body.workspace_ref, "workspace reference"),
            lead_owner_id=current.operator_id,
            lead_owner_name=current.operator_name,
        )
        db.add(project)
        db.flush()
        db.add(
            Membership(
                project_id=project.id,
                operator_id=current.operator_id,
                operator_name=current.operator_name,
                role="owner",
            )
        )
        db.flush()
        db.refresh(project)
        access = ProjectAccess(
            project, "owner", current.operator_id, current.operator_name, "project.create"
        )
        _audit(db, access, "project.created", f"project:{project.id}", name=project.name)
        return _project_info(project, "owner")

    @router.get("")
    def list_projects(current: Signed, db: Db) -> list[ProjectInfo]:
        """The projects the caller is a member of."""
        rows = db.execute(
            select(Project, Membership.role)
            .join(Membership, Membership.project_id == Project.id)
            .where(Membership.operator_id == current.operator_id)
            .order_by(Project.created_at)
        ).all()
        return [_project_info(project, role) for project, role in rows]

    @router.get("/{project_id}")
    def read(access: CanReadProject) -> ProjectInfo:
        return _project_info(access.project, access.role)

    @router.get("/{project_id}/members")
    def members(access: CanReadMembers, db: Db) -> list[MemberInfo]:
        rows = db.scalars(
            select(Membership)
            .where(Membership.project_id == access.project.id)
            .order_by(Membership.created_at)
        )
        return [
            MemberInfo(
                operator_id=row.operator_id,
                operator_name=row.operator_name,
                role=row.role,
                lead_owner=row.operator_id == access.project.lead_owner_id,
            )
            for row in rows
        ]

    @router.post("/{project_id}/members", status_code=201)
    def invite(
        body: Invitation,
        access: CanInvite,
        db: Db,
    ) -> MemberInfo:
        """Add an existing operator. Only owners may add owners."""
        access = lock_access(db, access)
        if body.role == "owner" and not allowed(access.role, "members.invite_owner"):
            raise HTTPException(status_code=403, detail="Only an owner may add an owner.")
        operator = db.scalar(
            select(Operator).where(func.lower(Operator.email) == normalize_email(body.email))
        )
        if operator is None:
            raise HTTPException(status_code=404, detail="No operator with this email.")
        member = Membership(
            project_id=access.project.id,
            operator_id=operator.id,
            operator_name=operator.display_name,
            role=body.role,
        )
        try:
            with db.begin_nested():
                db.add(member)
        except IntegrityError:
            raise HTTPException(status_code=409, detail="Already a member.") from None
        _audit(db, access, "member.added", f"operator:{operator.id}", role=body.role)
        return MemberInfo(
            operator_id=operator.id,
            operator_name=operator.display_name,
            role=body.role,
            lead_owner=False,
        )

    @router.patch("/{project_id}/members/{operator_id}")
    def change_role(
        operator_id: uuid.UUID,
        body: RoleChange,
        access: CanChangeRoles,
        db: Db,
    ) -> MemberInfo:
        """The lead owner always stays an owner; the interim's operator stays eligible."""
        access = lock_access(db, access)
        if operator_id == access.project.lead_owner_id and body.role != "owner":
            raise HTTPException(status_code=409, detail="The lead owner stays an owner.")
        member = _member(db, access.project.id, operator_id)
        previous = member.role
        if body.role not in INTERIM_ROLES and _is_interim_of(db, access.project, operator_id):
            # The interim must stay an Owner's or Maintainer's agent (governance).
            raise HTTPException(
                status_code=409, detail="This member's agent is the interim: designate another."
            )
        if previous != body.role:
            member.role = body.role
            _audit(
                db,
                access,
                "member.role_changed",
                f"operator:{operator_id}",
                previous=previous,
                role=body.role,
            )
        return MemberInfo(
            operator_id=member.operator_id,
            operator_name=member.operator_name,
            role=member.role,
            lead_owner=operator_id == access.project.lead_owner_id,
        )

    @router.delete("/{project_id}/members/{operator_id}", status_code=204)
    def remove(
        operator_id: uuid.UUID,
        access: CanRemoveMembers,
        db: Db,
    ) -> None:
        """Remove a member, never the lead owner, nor one whose agent is in the project."""
        access = lock_access(db, access)
        if operator_id == access.project.lead_owner_id:
            raise HTTPException(status_code=409, detail="The lead owner cannot be removed.")
        member = _member(db, access.project.id, operator_id)
        attached = db.scalar(
            select(ProjectAgent.id)
            .join(Agent, Agent.id == ProjectAgent.agent_id)
            .where(ProjectAgent.project_id == access.project.id, Agent.operator_id == operator_id)
            .limit(1)
        )
        if attached is not None:
            raise HTTPException(status_code=409, detail="Withdraw this member's agent first.")
        try:
            with db.begin_nested():
                db.delete(member)
        except IntegrityError:
            # For example, the member decided an approval: the record must stay.
            raise HTTPException(status_code=409, detail="This member has records here.") from None
        _audit(db, access, "member.removed", f"operator:{operator_id}", role=member.role)

    @router.put("/{project_id}/objective")
    def set_objective(body: NewObjective, access: CanSetObjective, db: Db) -> ProjectInfo:
        """Change the goal: a human's decision only, which wakes the director."""
        access = lock_access(db, access)
        project = access.project
        objective = _clean(body.objective, "objective")
        if objective != project.objective:
            project.objective = objective
            _audit(
                db,
                access,
                "project.objective_changed",
                f"project:{project.id}",
                sha256=hashlib.sha256(objective.encode()).hexdigest(),
            )
            director = db.scalar(
                select(ProjectAgent.id).where(
                    ProjectAgent.project_id == project.id, ProjectAgent.agent_role == "director"
                )
            )
            # Without a director, its interim directs from its own place.
            notify(db, director or project.interim_id, "The humans changed the project's goal.")
        return _project_info(project, access.role)

    @router.put("/{project_id}/interim")
    def set_interim(
        body: InterimChoice,
        access: CanSetInterim,
        db: Db,
    ) -> ProjectInfo:
        """The lead owner designates the interim director: an Owner's or Maintainer's agent."""
        access = lock_access(db, access)
        project = access.project
        if access.operator_id != project.lead_owner_id:
            raise HTTPException(status_code=403, detail="Only the lead owner may do this.")
        if body.project_agent_id is not None:
            row = db.execute(
                select(ProjectAgent.agent_role, Membership.role, ProjectAgent.manager_consent_at)
                .join(Agent, Agent.id == ProjectAgent.agent_id)
                .join(
                    Membership,
                    (Membership.project_id == ProjectAgent.project_id)
                    & (Membership.operator_id == Agent.operator_id),
                )
                .where(
                    ProjectAgent.id == body.project_agent_id,
                    ProjectAgent.project_id == project.id,
                )
                # Locked, so that a concurrent role change waits for this designation.
                .with_for_update(of=Membership)
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="No such agent in this project.")
            agent_role, operator_role, consent = row
            if agent_role == "director" or operator_role not in INTERIM_ROLES:
                raise HTTPException(
                    status_code=409,
                    detail="The interim must be the agent of an owner or a maintainer,"
                    " other than the director.",
                )
            if consent is None:
                raise HTTPException(
                    status_code=409,
                    detail="The agent's operator has not consented to its leading others.",
                )
        if project.direction == "interim" and project.interim_id != body.project_agent_id:
            # Nobody directs until the next heartbeat looks for who can.
            project.direction = "none"
            _audit(
                db,
                access,
                "project.direction_changed",
                f"project:{project.id}",
                **{"from": "interim", "to": "none"},
            )
        project.interim_id = body.project_agent_id
        _audit(
            db,
            access,
            "project.interim_set",
            f"project:{project.id}",
            interim=str(body.project_agent_id) if body.project_agent_id else "none",
        )
        return _project_info(project, access.role)

    return router
