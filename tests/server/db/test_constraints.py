"""Integrity rules the database enforces behind the server (docs/concepts/data-model.md)."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from swairm_server.db.models import (
    Agent,
    Approval,
    AuditEvent,
    Daemon,
    Membership,
    Message,
    Operator,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
    WakeRequest,
)

pytestmark = pytest.mark.db

SHA = "a" * 40


@dataclass
class World:
    operator: Operator
    daemon: Daemon
    project: Project
    director: ProjectAgent
    worker: ProjectAgent


# Any Argon2id-shaped value: the database checks the prefix only.
PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"  # noqa: S105 (not a real hash)


def add_operator(session: Session, name: str) -> tuple[Operator, Daemon]:
    operator = Operator(display_name=name, email=f"{name}@example.org", password_hash=PASSWORD_HASH)
    session.add(operator)
    session.flush()
    daemon = Daemon(
        operator_id=operator.id,
        operator_name=name,
        name="laptop",
        token_hash=hashlib.sha256(name.encode()).hexdigest(),
    )
    session.add(daemon)
    session.flush()
    return operator, daemon


def add_project(session: Session, operator: Operator, name: str = "alpha") -> Project:
    """A project and its creator's owner membership, in one transaction."""
    project = Project(
        name=name,
        objective="Build it",
        workspace_ref="https://forge.example/repo.git",
        lead_owner_id=operator.id,
        lead_owner_name=operator.display_name,
    )
    session.add(project)
    session.flush()
    session.add(
        Membership(
            project_id=project.id,
            operator_id=operator.id,
            operator_name=operator.display_name,
            role="owner",
        )
    )
    session.flush()
    return project


def add_project_agent(
    session: Session,
    project: Project,
    operator: Operator,
    daemon: Daemon,
    role: str,
    reports_to: ProjectAgent | None = None,
) -> ProjectAgent:
    agent = Agent(
        operator_id=operator.id,
        operator_name=operator.display_name,
        daemon_id=daemon.id,
        name=f"{role}-agent",
        runtime="claude-code",
    )
    session.add(agent)
    session.flush()
    member = ProjectAgent(
        project_id=project.id,
        agent_id=agent.id,
        agent_name=agent.name,
        agent_role=role,
        reports_to_id=reports_to.id if reports_to else None,
    )
    session.add(member)
    session.flush()
    return member


@pytest.fixture
def world(session: Session) -> World:
    operator, daemon = add_operator(session, "ada")
    project = add_project(session, operator)
    director = add_project_agent(session, project, operator, daemon, "director")
    worker = add_project_agent(session, project, operator, daemon, "worker", director)
    return World(operator, daemon, project, director, worker)


def rejected(session: Session, action: Callable[[], Any]) -> bool:
    """True when the database refuses what ``action`` adds or changes."""
    savepoint = session.begin_nested()
    try:
        action()
        session.flush()
    except IntegrityError, DBAPIError:
        savepoint.rollback()
        return True
    savepoint.rollback()
    return False


def test_project_defaults_follow_adr_0007(session: Session, world: World) -> None:
    session.refresh(world.project)
    project = world.project

    assert (project.max_attempts, project.max_failures, project.max_failures_human) == (3, 6, 9)
    assert (project.max_direct_reports, project.max_depth, project.wake_quota) == (5, 3, 6)
    assert project.wake_grouping_window == timedelta(minutes=2)
    assert project.fallback_wake_interval == timedelta(minutes=30)
    assert project.approval_timeout == timedelta(hours=24)
    assert (project.large_diff_lines, project.large_diff_deleted_files) == (1000, 20)
    assert (project.status, project.workspace_type) == ("active", "git")


@pytest.mark.parametrize(
    "values",
    [
        {"max_attempts": 6},  # not below max_failures
        {"max_failures_human": 6},  # not above max_failures
        {"max_attempts": 0},
        {"wake_quota": 0},
        {"approval_timeout": timedelta(0)},
        {"large_diff_lines": 1001},  # raised above the default
        {"large_diff_deleted_files": 21},
        {"large_diff_lines": 0},
        {"status": "paused"},
        {"workspace_type": "svn"},
    ],
)
def test_invalid_project_settings_are_refused(
    session: Session, world: World, values: dict[str, Any]
) -> None:
    def change() -> None:
        session.execute(update(Project).where(Project.id == world.project.id).values(**values))

    assert rejected(session, change)


def test_large_diff_thresholds_can_be_lowered(session: Session, world: World) -> None:
    def lower() -> None:
        session.execute(
            update(Project)
            .where(Project.id == world.project.id)
            .values(large_diff_lines=200, large_diff_deleted_files=5)
        )

    assert not rejected(session, lower)


def test_lead_owner_must_be_a_member(session: Session) -> None:
    operator, _ = add_operator(session, "bob")

    def add() -> None:
        session.add(
            Project(
                name="orphan",
                objective="x",
                workspace_ref="r",
                lead_owner_id=operator.id,
                lead_owner_name="bob",
            )
        )
        session.flush()
        # The check is deferred to commit; force it now.
        session.connection().exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")

    assert rejected(session, add)


@pytest.mark.parametrize(
    ("model", "column", "value"),
    [
        (Membership, "role", "admin"),
        (ProjectAgent, "agent_role", "boss"),
        (Agent, "status", "busy"),
        (Task, "status", "blocked"),
    ],
)
def test_unknown_enumerated_values_are_refused(
    session: Session, world: World, model: Any, column: str, value: str
) -> None:
    session.add(Task(project_id=world.project.id, title="t", description="d"))
    session.flush()

    def change() -> None:
        session.execute(update(model).values({column: value}))

    assert rejected(session, change)


def test_one_director_per_project(session: Session, world: World) -> None:
    assert rejected(
        session,
        lambda: add_project_agent(session, world.project, world.operator, world.daemon, "director"),
    )


def test_director_reports_to_nobody(session: Session, world: World) -> None:
    def change() -> None:
        session.execute(
            update(ProjectAgent)
            .where(ProjectAgent.id == world.director.id)
            .values(reports_to_id=world.worker.id)
        )

    assert rejected(session, change)


def test_agent_runs_on_its_operators_daemon(session: Session, world: World) -> None:
    other, _ = add_operator(session, "eve")

    def add() -> None:
        session.add(
            Agent(
                operator_id=other.id,
                operator_name="eve",
                daemon_id=world.daemon.id,
                name="x",
                runtime="y",
            )
        )

    assert rejected(session, add)


def test_daemon_token_hash_is_unique(session: Session, world: World) -> None:
    def add() -> None:
        session.add(
            Daemon(
                operator_id=world.operator.id,
                operator_name="ada",
                name="other",
                token_hash=world.daemon.token_hash,
            )
        )

    assert rejected(session, add)


def test_operator_email_is_unique_ignoring_case(session: Session, world: World) -> None:
    assert rejected(
        session,
        lambda: session.add(
            Operator(display_name="x", email="ADA@example.org", password_hash=PASSWORD_HASH)
        ),
    )


def test_references_stay_inside_one_project(session: Session, world: World) -> None:
    """A task, message, approval or wake request cannot point at another project's agent."""
    other_project = add_project(session, world.operator, "beta")
    outsider = add_project_agent(session, other_project, world.operator, world.daemon, "director")
    project_id = world.project.id

    cases: list[Callable[[], Any]] = [
        lambda: session.add(
            Task(project_id=project_id, title="t", description="d", assignee_id=outsider.id)
        ),
        lambda: session.add(
            Task(project_id=project_id, title="t", description="d", manager_id=outsider.id)
        ),
        lambda: session.add(
            Message(
                project_id=project_id,
                channel="logbook",
                sender_id=outsider.id,
                sender_name="x",
                content="c",
            )
        ),
        lambda: session.add(
            Approval(
                project_id=project_id,
                requested_by_id=outsider.id,
                requested_by_name="x",
                kind="plan",
                payload={},
            )
        ),
        lambda: session.add(
            WakeRequest(
                project_id=project_id,
                kind="progress",
                from_agent_id=world.worker.id,
                from_agent_name="w",
                to_agent_id=outsider.id,
                to_agent_name="x",
                reason="r",
            )
        ),
        lambda: session.add(
            ProjectAgent(
                project_id=project_id,
                agent_id=outsider.agent_id,
                agent_name="x",
                agent_role="worker",
                reports_to_id=outsider.id,
            )
        ),
        lambda: session.execute(
            update(Project).where(Project.id == project_id).values(interim_id=outsider.id)
        ),
    ]

    for case in cases:
        assert rejected(session, case)


def test_task_counters_and_timestamps(session: Session, world: World) -> None:
    task = Task(project_id=world.project.id, title="t", description="d")
    session.add(task)
    session.flush()
    session.refresh(task)

    assert (task.status, task.attempt_count, task.failure_count) == ("created", 0, 0)
    assert task.requires_human_approval is False
    assert task.created_at is not None and task.updated_at is not None
    assert task.completed_at is None
    assert rejected(
        session,
        lambda: session.execute(update(Task).where(Task.id == task.id).values(failure_count=-1)),
    )
    assert rejected(
        session,
        lambda: session.add(
            TaskDependency(project_id=world.project.id, task_id=task.id, depends_on_task_id=task.id)
        ),
    )


def approval(session: Session, world: World, **values: Any) -> Approval:
    task = Task(project_id=world.project.id, title="t", description="d")
    session.add(task)
    session.flush()
    fields: dict[str, Any] = {
        "project_id": world.project.id,
        "requested_by_id": world.worker.id,
        "requested_by_name": "worker-agent",
        "task_id": task.id,
        "kind": "sensitive_action",
        "commit_sha": SHA,
        "matched_rules": ["S2", "large_diff"],
    }
    fields.update(values)
    return Approval(**fields)


def test_valid_sensitive_action_approval(session: Session, world: World) -> None:
    request = approval(session, world, analysis={"files": 3}, justification="untrusted text")
    session.add(request)
    session.flush()
    session.refresh(request)

    assert request.decision == "pending"
    assert request.requested_at is not None
    assert request.matched_rules == ["S2", "large_diff"]


@pytest.mark.parametrize(
    "values",
    [
        {"commit_sha": None},  # bound to a commit
        {"task_id": None},
        {"kind": "plan", "payload": None},
        {"kind": "reorganization", "payload": None},
        {"kind": "merge_main", "commit_sha": None},
        {"commit_sha": "HEAD"},
        {"commit_sha": "A" * 40},
        {"matched_rules": ["S10"]},
        {"kind": "promotion"},
        {"decision": "approved"},  # decided without a human or a date
        {"decision": "maybe"},
    ],
)
def test_invalid_approvals_are_refused(
    session: Session, world: World, values: dict[str, Any]
) -> None:
    assert rejected(session, lambda: session.add(approval(session, world, **values)))


def test_a_plan_approval_needs_no_commit(session: Session, world: World) -> None:
    assert not rejected(
        session,
        lambda: session.add(
            approval(
                session,
                world,
                kind="plan",
                task_id=None,
                commit_sha=None,
                matched_rules=[],
                payload={},
            )
        ),
    )


def test_one_pending_request_for_the_same_thing(session: Session, world: World) -> None:
    def plan() -> Approval:
        return approval(session, world, kind="plan", task_id=None, commit_sha=None, payload={})

    first = approval(session, world)
    session.add_all([first, plan()])
    session.flush()
    again = {"task_id": first.task_id}
    assert rejected(session, lambda: session.add(approval(session, world, **again)))
    assert rejected(session, lambda: session.add(plan()))


def test_message_recipient_only_on_direct_channel(session: Session, world: World) -> None:
    def message(
        channel: str, recipient: ProjectAgent | None, team: ProjectAgent | None = None
    ) -> Message:
        return Message(
            team_id=team.id if team else None,
            project_id=world.project.id,
            channel=channel,
            sender_id=world.worker.id,
            sender_name="w",
            recipient_id=recipient.id if recipient else None,
            content="c",
        )

    assert not rejected(session, lambda: session.add(message("direct", world.director)))
    assert not rejected(session, lambda: session.add(message("logbook", None)))
    assert rejected(session, lambda: session.add(message("direct", None)))
    assert rejected(session, lambda: session.add(message("team", world.director)))
    assert rejected(session, lambda: session.add(message("chat", None)))
    # A team channel names its team, and no other channel does.
    assert not rejected(session, lambda: session.add(message("team", None, world.director)))
    assert rejected(session, lambda: session.add(message("team", None)))
    assert rejected(session, lambda: session.add(message("logbook", None, world.director)))


def test_audit_event_actor_rules(session: Session, world: World) -> None:
    def event(actor_type: str, with_id: bool) -> AuditEvent:
        return AuditEvent(
            actor_type=actor_type,
            actor_id=world.operator.id if with_id else None,
            actor_name="n",
            action="a",
            hash="0" * 64,
        )

    assert not rejected(session, lambda: session.add(event("system", False)))
    assert not rejected(session, lambda: session.add(event("operator", True)))
    assert rejected(session, lambda: session.add(event("system", True)))
    assert rejected(session, lambda: session.add(event("operator", False)))
    assert rejected(session, lambda: session.add(event("robot", True)))


def test_task_dependency_stays_inside_one_project(session: Session, world: World) -> None:
    other_project = add_project(session, world.operator, "beta")
    here = Task(project_id=world.project.id, title="a", description="d")
    there = Task(project_id=other_project.id, title="b", description="d")
    session.add_all([here, there])
    session.flush()

    def dependency(on: Task) -> TaskDependency:
        return TaskDependency(
            project_id=world.project.id, task_id=here.id, depends_on_task_id=on.id
        )

    sibling = Task(project_id=world.project.id, title="c", description="d")
    session.add(sibling)
    session.flush()
    assert not rejected(session, lambda: session.add(dependency(sibling)))
    assert rejected(session, lambda: session.add(dependency(there)))


def test_approval_is_decided_by_a_member_of_the_project(session: Session, world: World) -> None:
    outsider, _ = add_operator(session, "mallory")

    def decided_by(operator: Operator) -> Approval:
        return approval(
            session,
            world,
            decision="approved",
            decided_at=datetime.now(UTC),
            decided_by_operator_id=operator.id,
            decided_by_name=operator.display_name,
        )

    assert not rejected(session, lambda: session.add(decided_by(world.operator)))
    assert rejected(session, lambda: session.add(decided_by(outsider)))
