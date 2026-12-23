"""The failure ladder, tasks held for humans, and wakes (issue #29, ADR 0007)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from swairm_server import escalations
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.db.models import AuditEvent, ProjectAgent, Task, WakeRequest
from swairm_server.task_lifecycle import (
    SYSTEM,
    WORK_DEADLINE_SECONDS,
    Actor,
    release_overdue,
    report_failure,
    return_to_team,
)
from swairm_server.wakes import notify, take_wake
from tests.server.db.test_agents import World, make_world
from tests.server.db.test_bundles import LIMITS, _daemon
from tests.server.db.test_management import Manager, _add_agent
from tests.server.db.test_messaging import _worker
from tests.server.db.test_task_lifecycle import Team, _status, _task, _team

pytestmark = pytest.mark.db


@pytest.fixture
def client(server_url: str, tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(
        server_url, AuthSettings(registration="open", **LIMITS), BundleStore(tmp_path / "b")
    )
    with TestClient(app, base_url="https://testserver") as client:
        yield client


@pytest.fixture
def team(client: TestClient, engine: Engine) -> Team:
    return _team(engine, _daemon(client, "ada@example.org"))


@pytest.fixture
def director(engine: Engine, team: Team) -> uuid.UUID:
    """The team's manager reports to a director."""
    member = _add_agent(engine, team, "director", "director", None)
    with Session(engine) as db, db.begin():
        db.execute(
            update(ProjectAgent)
            .where(ProjectAgent.id == team.manager_id)
            .values(reports_to_id=member)
        )
    return member


def _fail(engine: Engine, team: Team, task_id: uuid.UUID, times: int = 1) -> Task:
    """The task is taken by the worker and fails, ``times`` times."""
    for _ in range(times):
        with Session(engine) as db, db.begin():
            task = db.get_one(Task, task_id)
            task.status, task.assignee_id = "in_progress", team.worker_id
            report_failure(db, task, SYSTEM)
    return _status(engine, task_id)


def _wakes(engine: Engine, agent: uuid.UUID) -> list[WakeRequest]:
    with Session(engine) as db:
        rows = list(
            db.scalars(
                select(WakeRequest)
                .where(WakeRequest.to_agent_id == agent)
                .order_by(WakeRequest.requested_at, WakeRequest.id)
            )
        )
        db.expunge_all()
        return rows


# --- Ladder --------------------------------------------------------------------------


def test_a_failing_task_climbs_one_agent_level_then_reaches_the_humans(
    engine: Engine, team: Team, director: uuid.UUID
) -> None:
    task_id = _task(engine, team)
    task = _fail(engine, team, task_id, 2)
    assert (task.status, task.escalation) == ("ready", "none")
    task = _fail(engine, team, task_id)
    assert (task.status, task.escalation, task.manager_id) == ("failed", "none", team.manager_id)
    assert len(_wakes(engine, team.manager_id)) == 1

    task = _fail(engine, team, task_id, 3)
    assert (task.failure_count, task.status) == (6, "failed")
    assert (task.escalation, task.manager_id) == ("superior", director)
    assert len(_wakes(engine, director)) == 1

    # The director's last round, without a step in between.
    task = _fail(engine, team, task_id, 2)
    assert (task.failure_count, task.escalation) == (8, "superior")
    task = _fail(engine, team, task_id)
    assert (task.status, task.escalation, task.manager_id) == ("failed", "human", director)
    with Session(engine) as db:
        steps = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "task.escalated").order_by(AuditEvent.id)
        ).all()
    assert [(s.actor_type, (s.details or {})["to"]) for s in steps] == [
        ("system", "superior"),
        ("system", "human"),
    ]


def test_above_a_director_there_are_only_humans(engine: Engine, team: Team) -> None:
    """The team's manager has no superior here, like a director."""
    task = _fail(engine, team, _task(engine, team, failure_count=5))
    assert (task.status, task.escalation) == ("failed", "human")


def test_returned_work_climbs_too(engine: Engine, team: Team, director: uuid.UUID) -> None:
    task_id = _task(engine, team, status="in_review", assignee_id=team.worker_id, failure_count=5)
    with Session(engine) as db, db.begin():
        return_to_team(db, db.get_one(Task, task_id), SYSTEM)
    task = _status(engine, task_id)
    assert (task.status, task.escalation, task.manager_id) == ("failed", "superior", director)


def test_once_humans_took_over_every_new_failure_comes_back_to_them(
    engine: Engine, team: Team
) -> None:
    held = {"escalation": "human", "failure_count": 9, "assignee_id": team.worker_id}
    agent = Actor("agent", team.manager_id, "manager-1")
    human = Actor("operator", team.manager_id, "Ada")
    for actor, status in ((agent, "failed"), (human, "ready")):
        task_id = _task(engine, team, status="in_review", **held)
        with Session(engine) as db, db.begin():
            return_to_team(db, db.get_one(Task, task_id), actor)
        task = _status(engine, task_id)
        assert (task.status, task.escalation) == (status, "human")
    # A human's retry gives one round of attempts, no more.
    retried = _fail(engine, team, _task(engine, team, status="ready", **held), 2)
    assert (retried.status, retried.escalation) == ("ready", "human")
    retried = _fail(engine, team, retried.id)
    assert (retried.status, retried.escalation) == ("failed", "human")
    assert "human's decision" in _wakes(engine, team.manager_id)[-1].reason


def test_an_abandoned_task_wakes_its_manager(engine: Engine, team: Team) -> None:
    task_id = _task(engine, team, status="in_progress", assignee_id=team.worker_id)
    late = datetime.now(UTC) + timedelta(seconds=WORK_DEADLINE_SECONDS + 60)
    with Session(engine) as db, db.begin():
        assert release_overdue(db, late) == 1
    assert _status(engine, task_id).status == "ready"
    (wake,) = _wakes(engine, team.manager_id)
    assert (wake.kind, wake.from_agent_id) == ("event", None)
    assert str(task_id) in wake.reason


def test_agents_cannot_act_on_a_task_held_for_humans(
    client: TestClient, engine: Engine, team: Team
) -> None:
    manager = Manager(client, team)
    task_id = str(_task(engine, team, status="failed", escalation="human", failure_count=9))
    part = {"title": "t", "description": "d"}
    for tool, arguments in (
        ("resolve_failure", {"task_id": task_id, "decision": "retry"}),
        ("resolve_failure", {"task_id": task_id, "decision": "split", "subtasks": [part, part]}),
        ("resolve_failure", {"task_id": task_id, "decision": "escalate", "comment": "c"}),
        ("create_subtask", {"parent_task_id": task_id, **part}),
    ):
        assert "humans" in manager.refused(tool, **arguments)
    manager.refused("assign_task", task_id=task_id, assign_to=None)


def test_a_managers_own_escalation_counts_as_the_one_level(
    client: TestClient, engine: Engine, team: Team, director: uuid.UUID
) -> None:
    task_id = _task(engine, team, status="failed", failure_count=3)
    arguments = {"task_id": str(task_id), "decision": "escalate", "comment": "Too hard"}
    Manager(client, team).ok("resolve_failure", **arguments)
    task = _status(engine, task_id)
    assert (task.escalation, task.manager_id) == ("superior", director)
    # Not climbed again at max_failures: the director has its round.
    assert _fail(engine, team, task_id, 3).escalation == "superior"
    Manager(client, team, director).ok("resolve_failure", **arguments)
    assert _status(engine, task_id).escalation == "human"


def test_a_subtask_starts_from_its_parents_step(
    client: TestClient, engine: Engine, team: Team
) -> None:
    parent = _task(engine, team, status="failed", failure_count=7, escalation="superior")
    created = Manager(client, team).ok(
        "create_subtask", parent_task_id=str(parent), title="t", description="d"
    )
    task = _status(engine, uuid.UUID(created["task_id"]))
    assert (task.failure_count, task.escalation) == (7, "superior")


def test_a_subtask_starts_from_the_count_of_a_failed_sibling(
    client: TestClient, engine: Engine, team: Team
) -> None:
    parent = _task(engine, team, status="failed", failure_count=3)
    _task(engine, team, status="failed", failure_count=5, parent_task_id=parent)
    created = Manager(client, team).ok(
        "create_subtask", parent_task_id=str(parent), title="t", description="d"
    )
    assert _status(engine, uuid.UUID(created["task_id"])).failure_count == 5


# --- Humans --------------------------------------------------------------------------


@pytest.fixture
def world(server_url: str) -> Iterator[World]:
    with make_world(server_url) as world:
        yield world


def _held(world: World, engine: Engine, **values: Any) -> str:
    fields = {"status": "failed", "escalation": "human", "failure_count": 9, "attempt_count": 3}
    with Session(engine) as db, db.begin():
        task = Task(
            project_id=uuid.UUID(world.project), title="t", description="d", **(fields | values)
        )
        db.add(task)
        db.flush()
        return str(task.id)


def test_only_an_owner_or_a_maintainer_decides(world: World, engine: Engine) -> None:
    task = _held(world, engine)
    base = f"/api/projects/{world.project}/escalations"
    for who, code in (("sam", 404), ("oda", 403), ("dan", 403)):
        answer = world.api.call(world.users[who], "POST", f"{base}/{task}", {"decision": "retry"})
        assert answer.status_code == code
    listed = world.api.call(world.users["oda"], "GET", base).json()
    assert [t["task_id"] for t in listed] == [task]
    body = {"decision": "retry", "comment": "Use the new API"}
    answer = world.api.call(world.users["mia"], "POST", f"{base}/{task}", body)
    assert (answer.status_code, answer.json()["status"]) == (200, "ready")
    row = _status(engine, uuid.UUID(task))
    assert (row.attempt_count, row.failure_count, row.feedback) == (0, 9, "Use the new API")
    assert row.escalation == "human"
    with Session(engine) as db:
        event = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "escalation.resolved")
        ).one()
    assert (event.actor_type, event.actor_name, event.details) == ("operator", "mia", body)
    # Settled: a second decision has nothing to decide.
    assert world.api.call(world.users["ada"], "POST", f"{base}/{task}", body).status_code == 409
    assert world.api.call(world.users["ada"], "GET", base).json() == []


def test_humans_cancel_only_what_reached_them(world: World, engine: Engine) -> None:
    held, other = _held(world, engine), _held(world, engine, escalation="superior")
    base = f"/api/projects/{world.project}/escalations"
    cancel = {"decision": "cancel"}
    assert world.api.call(world.users["ada"], "POST", f"{base}/{other}", cancel).status_code == 409
    assert world.api.call(world.users["ada"], "POST", f"{base}/{held}", cancel).status_code == 200
    assert _status(engine, uuid.UUID(held)).status == "cancelled"
    unknown = f"{base}/{uuid.uuid4()}"
    assert world.api.call(world.users["ada"], "POST", unknown, cancel).status_code == 404


def test_a_human_sees_what_cancelling_would_finish(world: World, engine: Engine) -> None:
    parent = _held(world, engine, escalation="none", failure_count=3)
    _held(world, engine, status="done", parent_task_id=uuid.UUID(parent))
    held = _held(world, engine, parent_task_id=uuid.UUID(parent))
    base, ada = f"/api/projects/{world.project}/escalations", world.users["ada"]
    (listed,) = world.api.call(ada, "GET", base).json()
    assert listed["cancelling_also_finishes"] == [parent]
    body: dict[str, Any] = {"decision": "cancel"}
    assert world.api.call(ada, "POST", f"{base}/{held}", body).status_code == 409
    assert _status(engine, uuid.UUID(held)).status == "failed"
    body["also_finishes"] = [parent]
    assert world.api.call(ada, "POST", f"{base}/{held}", body).status_code == 200
    assert _status(engine, uuid.UUID(parent)).status == "done"


# --- Wakes ---------------------------------------------------------------------------


def test_an_agent_wakes_its_direct_superior_only(
    client: TestClient, engine: Engine, team: Team, director: uuid.UUID
) -> None:
    worker = _worker(client, engine, team, team.worker_id)
    assert worker.ok("report_progress", message="Half done")["sent_to"] == "manager-1"
    Manager(client, team).ok("escalate", reason="Two plans conflict")
    assert [(w.kind, w.from_agent_name) for w in _wakes(engine, team.manager_id)] == [
        ("progress", "worker-1")
    ]
    assert [(w.kind, w.reason) for w in _wakes(engine, director)] == [
        ("escalation", "Two plans conflict")
    ]
    with Session(engine) as db:
        asked = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "wake.requested").order_by(AuditEvent.id)
        ).all()
    assert [(e.actor_name, e.details) for e in asked] == [
        ("worker-1", {"kind": "progress", "message": "Half done"}),
        ("manager-1", {"kind": "escalation", "message": "Two plans conflict"}),
    ]
    assert "no superior" in Manager(client, team, director).refused("escalate", reason="x")


def test_waiting_requests_are_bounded(
    client: TestClient, engine: Engine, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(escalations, "MAX_PENDING", 1)
    worker = _worker(client, engine, team, team.worker_id)
    worker.ok("report_progress", message="1")
    assert "wait already" in worker.refused("report_progress", message="2")


def _ask(engine: Engine, team: Team, at: datetime, sender: uuid.UUID | None = None) -> None:
    with Session(engine) as db, db.begin():
        if sender is None:
            notify(db, team.manager_id, "An event")
            db.execute(
                update(WakeRequest)
                .where(WakeRequest.from_agent_id.is_(None), WakeRequest.delivered_at.is_(None))
                .values(requested_at=at)
            )
        else:
            db.add(
                WakeRequest(
                    project_id=team.project_id,
                    kind="progress",
                    from_agent_id=sender,
                    from_agent_name="w",
                    to_agent_id=team.manager_id,
                    to_agent_name="m",
                    reason="r",
                    requested_at=at,
                )
            )


def _take(engine: Engine, agent: uuid.UUID, at: datetime) -> int:
    with Session(engine) as db, db.begin():
        return len(take_wake(db, (agent,), at))


def test_close_requests_make_one_wake(engine: Engine, team: Team) -> None:
    start = datetime.now(UTC)
    _ask(engine, team, start, team.worker_id)
    _ask(engine, team, start + timedelta(seconds=90))
    assert _take(engine, team.manager_id, start + timedelta(seconds=100)) == 0
    assert _take(engine, team.manager_id, start + timedelta(seconds=121)) == 2
    assert _take(engine, team.manager_id, start + timedelta(hours=2)) == 0


def test_beyond_the_quota_requests_wait_and_are_never_dropped(engine: Engine, team: Team) -> None:
    start = datetime.now(UTC)
    for n in range(6):
        at = start + timedelta(minutes=5 * n)
        _ask(engine, team, at, team.worker_id)
        assert _take(engine, team.manager_id, at + timedelta(minutes=3)) == 1
    at = start + timedelta(minutes=30)
    _ask(engine, team, at, team.worker_id)
    assert _take(engine, team.manager_id, at + timedelta(minutes=10)) == 0
    # The first wake is more than an hour old: the quota allows one again.
    assert _take(engine, team.manager_id, start + timedelta(minutes=64)) == 1


def test_a_wake_by_someone_else_delivers_what_waits(engine: Engine, team: Team) -> None:
    start = datetime.now(UTC)
    for n in range(6):
        at = start + timedelta(minutes=5 * n)
        _ask(engine, team, at, team.worker_id)
        assert _take(engine, team.manager_id, at + timedelta(minutes=3)) == 1
    at = start + timedelta(minutes=30)
    _ask(engine, team, at, team.worker_id)
    _ask(engine, team, at + timedelta(minutes=1))
    assert _take(engine, team.manager_id, at + timedelta(minutes=2)) == 0
    assert _take(engine, team.manager_id, at + timedelta(minutes=3)) == 2
