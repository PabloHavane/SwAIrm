"""Operators' agents, and their place in the organization chart (docs/coordination/agents.md).

An operator registers an agent on one of their own daemons, then attaches it to a
project they work in. It starts as a worker without a superior, so it gets no task
until an owner or a maintainer places it. Two decisions stay personal: only the lead
owner designates the director, among their own agents, and only an agent's operator
consents to its being a manager.

Every change to a chart takes the audit chain's lock first (``lock_chain``), which
serializes them: two concurrent changes cannot exceed a limit or build a cycle.
"""

import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from swairm_server.audit import lock_chain, record_event
from swairm_server.auth import Db, Signed
from swairm_server.db.models import Agent, Daemon, Membership, Project, ProjectAgent, Task
from swairm_server.direction import director_of, settle_direction
from swairm_server.projects import Permission, ProjectAccess, allowed, lock_access
from swairm_server.task_lifecycle import HELD, WORK_RIGHT, Actor
from swairm_server.wakes import notify
from swairm_shared.protocol import AGENT_NAME_PATTERN

AgentRole = Literal["director", "manager", "worker"]
# Roles that may have subordinates.
SUPERIORS: Final = frozenset({"director", "manager"})
# Shown to other agents: a short, plain name leaves no room for instructions.
AgentName = Annotated[str, Field(pattern=AGENT_NAME_PATTERN)]
Runtime = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,39}$")]
# Provisional technical limit, against runaway registrations.
MAX_AGENTS_PER_OPERATOR: Final = 50

CanAttach = Annotated[ProjectAccess, Depends(Permission("agents.attach"))]
CanReadAgents = Annotated[ProjectAccess, Depends(Permission("agents.read"))]
CanPlace = Annotated[ProjectAccess, Depends(Permission("agents.place"))]
CanConsent = Annotated[ProjectAccess, Depends(Permission("agents.consent"))]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewAgent(_Strict):
    daemon_id: uuid.UUID
    name: AgentName
    runtime: Runtime


class Attachment(_Strict):
    agent_id: uuid.UUID


class Placement(_Strict):
    """The agent's whole place: every field is given, so that nothing is implied."""

    agent_role: AgentRole
    reports_to_id: uuid.UUID | None
    domain: AgentName | None


class Consent(_Strict):
    manager: bool


class AgentInfo(BaseModel):
    id: uuid.UUID
    daemon_id: uuid.UUID
    name: str
    runtime: str
    status: str
    created_at: datetime


class ProjectAgentInfo(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    agent_name: str
    agent_role: str
    domain: str | None
    reports_to_id: uuid.UUID | None
    operator_id: uuid.UUID
    operator_name: str
    manager_consent: bool


def _agent_info(agent: Agent) -> AgentInfo:
    return AgentInfo(
        id=agent.id,
        daemon_id=agent.daemon_id,
        name=agent.name,
        runtime=agent.runtime,
        status=agent.status,
        created_at=agent.created_at,
    )


def _member_info(member: ProjectAgent, agent: Agent) -> ProjectAgentInfo:
    return ProjectAgentInfo(
        id=member.id,
        agent_id=agent.id,
        agent_name=member.agent_name,
        agent_role=member.agent_role,
        domain=member.domain,
        reports_to_id=member.reports_to_id,
        operator_id=agent.operator_id,
        operator_name=agent.operator_name,
        manager_consent=member.manager_consent_at is not None,
    )


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=409, detail=detail)


def find_agent(
    db: Session, project_id: uuid.UUID, member_id: uuid.UUID
) -> tuple[ProjectAgent, Agent]:
    row = db.execute(
        select(ProjectAgent, Agent)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .where(ProjectAgent.id == member_id, ProjectAgent.project_id == project_id)
        .execution_options(populate_existing=True)
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="No such agent in this project.")
    return row[0], row[1]


def _may_work(db: Session, project_id: uuid.UUID, operator_id: uuid.UUID) -> bool:
    role = db.scalar(
        select(Membership.role).where(
            Membership.project_id == project_id, Membership.operator_id == operator_id
        )
    )
    return allowed(role, WORK_RIGHT)


def check_place(
    chart: dict[uuid.UUID, uuid.UUID | None],
    member_id: uuid.UUID,
    superior_id: uuid.UUID | None,
    max_direct_reports: int,
    max_depth: int,
) -> str | None:
    """Whether ``member_id`` may report to ``superior_id`` in ``chart`` (agent -> superior);
    the reason if not. Depth counts the reporting links above the lowest agent."""
    if superior_id is None:
        return None
    above = 1
    node: uuid.UUID | None = superior_id
    while node is not None:
        if node == member_id or above > len(chart) + 1:
            return "This would make the agent its own superior."
        node = chart.get(node)
        above += node is not None
    below, level = 0, {member_id}
    while level := {agent for agent, boss in chart.items() if boss in level}:
        below += 1
    if above + below > max_depth:
        return "The hierarchy would be deeper than the project allows."
    if chart.get(member_id) == superior_id:
        # It keeps its superior, whose team does not grow: an agent of a team over the
        # limit can be promoted, to split that team.
        return None
    reports = sum(boss == superior_id for agent, boss in chart.items() if agent != member_id)
    if reports >= max_direct_reports:
        return "This superior has as many direct reports as the project allows."
    return None


def _check_role_change(
    db: Session,
    project: Project,
    member: ProjectAgent,
    agent: Agent,
    to: str,
) -> None:
    """The rules of a change of role; raises 403 or 409."""
    if to == "director":
        if agent.operator_id != project.lead_owner_id:
            raise _conflict("The director must be one of the lead owner's agents.")
        if project.interim_id == member.id:
            raise _conflict("This agent is the interim director: designate another first.")
        if db.scalar(
            select(ProjectAgent.id).where(
                ProjectAgent.project_id == project.id, ProjectAgent.agent_role == "director"
            )
        ):
            raise _conflict("The project already has a director.")
    if to == "manager":
        if member.manager_consent_at is None:
            raise _conflict("The agent's operator has not consented to its being a manager.")
        # Consent outlives a demotion: the operator's role is what counts now.
        if not _may_work(db, project.id, agent.operator_id):
            raise _conflict("The agent's operator may not work on this project's tasks.")
    if to == "worker":
        if db.scalar(select(exists().where(ProjectAgent.reports_to_id == member.id))):
            raise _conflict("Other agents report to this one: move them first.")
        if db.scalar(
            select(
                exists().where(
                    Task.manager_id == member.id, Task.status.not_in(("done", "cancelled"))
                )
            )
        ):
            raise _conflict("This agent still manages tasks.")
    elif db.scalar(select(exists().where(Task.assignee_id == member.id, Task.status.in_(HELD)))):
        raise _conflict("This agent is working on a task.")


def place_agent(
    db: Session,
    project: Project,
    placed: tuple[ProjectAgent, Agent],
    place: tuple[str, uuid.UUID | None, str | None],
    actor: Actor,
) -> None:
    """Give an agent its role, superior and domain, and audit it; 404 or 409 if the rules
    refuse. The caller holds the audit chain's lock and checked who may decide."""
    member, agent = placed
    role, reports_to_id, domain = place
    if role != member.agent_role:
        _check_role_change(db, project, member, agent, role)
    if role == "director" and reports_to_id is not None:
        raise _conflict("The director reports to nobody.")
    chart = {
        row.id: row
        for row in db.scalars(select(ProjectAgent).where(ProjectAgent.project_id == project.id))
    }
    if reports_to_id is not None:
        superior = chart.get(reports_to_id)
        if superior is None:
            raise HTTPException(status_code=404, detail="No such superior in this project.")
        if superior.agent_role not in SUPERIORS:
            raise _conflict("The superior must be a manager or the director.")
    problem = check_place(
        {row.id: row.reports_to_id for row in chart.values()},
        member.id,
        reports_to_id,
        project.max_direct_reports,
        project.max_depth,
    )
    if problem is not None:
        raise _conflict(problem)
    before = (member.agent_role, member.reports_to_id, member.domain)
    if before == place:
        return
    member.agent_role, member.reports_to_id, member.domain = place
    db.flush()
    if before[1] != reports_to_id:
        notify(db, before[1], f"Agent {member.id} left your team.")
        notify(db, reports_to_id, f"Agent {member.id} joined your team.")
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="agent.placed",
        target=f"project_agent:{member.id}",
        details={
            "previous_role": before[0],
            "role": role,
            "previous_superior": str(before[1]) if before[1] else "none",
            "superior": str(reports_to_id) if reports_to_id else "none",
            "domain": domain or "none",
        },
        project_id=project.id,
    )


def build_router() -> APIRouter:
    router = APIRouter()

    @router.post("/api/agents", status_code=201)
    def register(body: NewAgent, current: Signed, db: Db) -> AgentInfo:
        """Register an agent on one of the operator's own daemons."""
        lock_chain(db)
        daemon = db.scalar(
            select(Daemon).where(
                Daemon.id == body.daemon_id,
                Daemon.operator_id == current.operator_id,
                Daemon.revoked_at.is_(None),
            )
        )
        if daemon is None:
            raise HTTPException(status_code=404, detail="No such daemon.")
        count = db.scalar(select(func.count()).where(Agent.operator_id == current.operator_id))
        if (count or 0) >= MAX_AGENTS_PER_OPERATOR:
            raise _conflict("You have too many agents.")
        agent = Agent(
            operator_id=current.operator_id,
            operator_name=current.operator_name,
            daemon_id=daemon.id,
            name=body.name,
            runtime=body.runtime,
        )
        db.add(agent)
        db.flush()
        db.refresh(agent)
        record_event(
            db,
            actor_type="operator",
            actor_id=current.operator_id,
            actor_name=current.operator_name,
            action="agent.registered",
            target=f"agent:{agent.id}",
            details={"name": agent.name, "daemon": str(daemon.id)},
        )
        return _agent_info(agent)

    @router.get("/api/agents")
    def list_agents(current: Signed, db: Db) -> list[AgentInfo]:
        """The signed-in operator's own agents."""
        agents = db.scalars(
            select(Agent)
            .where(Agent.operator_id == current.operator_id)
            .order_by(Agent.created_at, Agent.id)
        )
        return [_agent_info(agent) for agent in agents]

    @router.get("/api/projects/{project_id}/agents")
    def chart(access: CanReadAgents, db: Db) -> list[ProjectAgentInfo]:
        rows = db.execute(
            select(ProjectAgent, Agent)
            .join(Agent, Agent.id == ProjectAgent.agent_id)
            .where(ProjectAgent.project_id == access.project.id)
            .order_by(ProjectAgent.created_at, ProjectAgent.id)
        ).all()
        return [_member_info(member, agent) for member, agent in rows]

    @router.post("/api/projects/{project_id}/agents", status_code=201)
    def attach(body: Attachment, access: CanAttach, db: Db) -> ProjectAgentInfo:
        """Attach one of the caller's own agents, as a worker without a superior."""
        access = lock_access(db, access)
        project = access.project
        agent = db.scalar(
            select(Agent)
            .join(Daemon, Daemon.id == Agent.daemon_id)
            .where(
                Agent.id == body.agent_id,
                Agent.operator_id == access.operator_id,
                Daemon.revoked_at.is_(None),
            )
        )
        if agent is None:
            raise HTTPException(status_code=404, detail="No such agent.")
        others = db.execute(
            select(ProjectAgent.agent_id, ProjectAgent.agent_name).where(
                ProjectAgent.project_id == project.id
            )
        ).all()
        if any(agent_id == agent.id for agent_id, _ in others):
            raise _conflict("This agent is already in the project.")
        # Agents know each other by name: a lookalike could pass for another one.
        if _folded(agent.name) in {_folded(name) for _, name in others}:
            raise _conflict("Another agent of the project has this name.")
        member = ProjectAgent(
            project_id=project.id, agent_id=agent.id, agent_name=agent.name, agent_role="worker"
        )
        db.add(member)
        db.flush()
        db.refresh(member)
        _audit(db, access, "agent.attached", member, name=agent.name)
        if (director := director_of(db, project.id)) is not None:
            notify(db, director.id, f"Agent {member.id} joined the project, without a team yet.")
        return _member_info(member, agent)

    @router.put("/api/projects/{project_id}/agents/{member_id}/consent")
    def consent(
        member_id: uuid.UUID, body: Consent, access: CanConsent, db: Db
    ) -> ProjectAgentInfo:
        """The agent's operator agrees, or no longer agrees, that it may be a manager."""
        access = lock_access(db, access)
        project = access.project
        member, agent = find_agent(db, project.id, member_id)
        if agent.operator_id != access.operator_id:
            # Personal: nobody can give it in the operator's place (docs/concepts/governance.md).
            raise HTTPException(status_code=403, detail="Only the agent's operator may do this.")
        if body.manager and not allowed(access.role, WORK_RIGHT):
            raise HTTPException(status_code=403, detail="Your role does not allow this.")
        if not body.manager and member.agent_role == "manager":
            raise _conflict("This agent is a manager: have it placed as a worker first.")
        if body.manager != (member.manager_consent_at is not None):
            member.manager_consent_at = datetime.now(UTC) if body.manager else None
            db.flush()
            _audit(db, access, "agent.manager_consent", member, given=str(body.manager).lower())
            if project.interim_id == member.id:
                # It directs, or stops directing, at once.
                settle_direction(db, project)
        return _member_info(member, agent)

    @router.put("/api/projects/{project_id}/agents/{member_id}")
    def place(member_id: uuid.UUID, body: Placement, access: CanPlace, db: Db) -> ProjectAgentInfo:
        """Set an agent's role and superior in the organization chart."""
        access = lock_access(db, access)
        project = access.project
        member, agent = find_agent(db, project.id, member_id)
        if (
            "director" in (member.agent_role, body.agent_role)
            and access.operator_id != project.lead_owner_id
        ):
            # The lead owner's agent, and theirs alone to designate or change (governance).
            raise HTTPException(status_code=403, detail="Only the lead owner may do this.")
        place_agent(
            db,
            project,
            (member, agent),
            (body.agent_role, body.reports_to_id, body.domain),
            Actor("operator", access.operator_id, access.operator_name),
        )
        return _member_info(member, agent)

    return router


def _folded(name: str) -> str:
    """Names that differ only by case, spaces or punctuation are the same name."""
    return re.sub(r"[ ._-]", "", name).casefold()


def _audit(
    db: Session, access: ProjectAccess, action: str, member: ProjectAgent, **details: str
) -> None:
    record_event(
        db,
        actor_type="operator",
        actor_id=access.operator_id,
        actor_name=access.operator_name,
        action=action,
        target=f"project_agent:{member.id}",
        details=details,
        project_id=member.project_id,
    )
