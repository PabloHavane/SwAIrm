"""Task lifecycle, assignment by push and worker tools, against the development database."""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from swairm_server import task_lifecycle
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.daemon_link import PATH
from swairm_server.db.models import (
    Agent,
    AuditEvent,
    Daemon,
    Membership,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_server.task_lifecycle import (
    SYSTEM,
    InvalidTransition,
    OfferBook,
    assign_for_daemon,
    daemon_answered,
    expire_offers,
    promote_ready,
    release_overdue,
    transition,
)
from swairm_shared import protocol
from swairm_shared.protocol import MCP_PATH, MCP_TASK_HEADER
from tests.server.db.test_bundles import BUNDLE, COMMIT, LIMITS, _daemon

pytestmark = pytest.mark.db


@dataclass
class Team:
    daemon_id: uuid.UUID
    token: str
    project_id: uuid.UUID
    manager_id: uuid.UUID
    worker_id: uuid.UUID


def _agent(
    db: Session, daemon: Daemon, project: Project, name: str, role: str, boss: Any
) -> uuid.UUID:
    agent = Agent(
        operator_id=daemon.operator_id,
        operator_name=daemon.operator_name,
        daemon_id=daemon.id,
        name=name,
        runtime="claude-code",
    )
    db.add(agent)
    db.flush()
    member = ProjectAgent(
        project_id=project.id,
        agent_id=agent.id,
        agent_name=name,
        agent_role=role,
        reports_to_id=boss,
    )
    db.add(member)
    db.flush()
    return member.id


def _team(engine: Engine, daemon: dict[str, str], role: str = "owner") -> Team:
    """A project with a manager and one worker reporting to it, both on the daemon."""
    with Session(engine) as db, db.begin():
        d = db.get_one(Daemon, uuid.UUID(daemon["id"]))
        project = Project(
            name="p",
            objective="o",
            workspace_ref="https://example.org/r.git",
            lead_owner_id=d.operator_id,
            lead_owner_name=d.operator_name,
        )
        db.add(project)
        db.flush()
        db.add(
            Membership(
                project_id=project.id,
                operator_id=d.operator_id,
                operator_name=d.operator_name,
                role="owner",
            )
        )
        db.flush()
        manager = _agent(db, d, project, "manager-1", "manager", None)
        worker = _agent(db, d, project, "worker-1", "worker", manager)
        if role != "owner":
            # The lead owner stays a member; only this test's operator role changes.
            db.execute(
                update(Membership).where(Membership.project_id == project.id).values(role=role)
            )
        return Team(d.id, daemon["token"], project.id, manager, worker)


def _task(
    engine: Engine, team: Team, status: str = "ready", manager: Any = "team", **kw: Any
) -> uuid.UUID:
    with Session(engine) as db, db.begin():
        task = Task(
            project_id=team.project_id,
            title=kw.pop("title", "t"),
            description="d",
            status=status,
            manager_id=team.manager_id if manager == "team" else manager,
            **kw,
        )
        db.add(task)
        db.flush()
        return task.id


def _status(engine: Engine, task_id: uuid.UUID) -> Task:
    with Session(engine) as db:
        task = db.get_one(Task, task_id)
        db.expunge(task)
        return task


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


def _assign(engine: Engine, team: Team, book: OfferBook | None = None) -> list[protocol.TaskOffer]:
    with Session(engine) as db, db.begin():
        return assign_for_daemon(db, team.daemon_id, book or OfferBook())


# --- State machine -----------------------------------------------------------------


def test_transitions_are_audited(engine: Engine, team: Team) -> None:
    task_id = _task(engine, team, status="created")
    with Session(engine) as db, db.begin():
        transition(db, db.get_one(Task, task_id), "ready", SYSTEM, "test")
        with pytest.raises(InvalidTransition):
            transition(db, db.get_one(Task, task_id), "done", SYSTEM)
    with Session(engine) as db:
        details = db.scalars(
            select(AuditEvent.details).where(AuditEvent.action == "task.status_changed")
        ).all()
    assert details == [{"from": "created", "to": "ready", "reason": "test"}]


def test_a_task_becomes_ready_when_its_dependencies_are_done(engine: Engine, team: Team) -> None:
    first = _task(engine, team, status="in_progress")
    second = _task(engine, team, status="created")
    unpublished = _task(engine, team, status="created", manager=None)
    with Session(engine) as db, db.begin():
        db.add(TaskDependency(project_id=team.project_id, task_id=second, depends_on_task_id=first))
    with Session(engine) as db, db.begin():
        assert promote_ready(db, [team.project_id]) == 0
        db.execute(update(Task).where(Task.id == first).values(status="done"))
        assert promote_ready(db, [team.project_id]) == 1
    assert _status(engine, second).status == "ready"
    assert _status(engine, unpublished).status == "created"


def test_finishing_a_task_readies_the_tasks_that_waited_for_it(engine: Engine, team: Team) -> None:
    first = _task(engine, team, status="in_review")
    second = _task(engine, team, status="created")
    with Session(engine) as db, db.begin():
        db.add(TaskDependency(project_id=team.project_id, task_id=second, depends_on_task_id=first))
    with Session(engine) as db, db.begin():
        transition(db, db.get_one(Task, first), "done", SYSTEM)
    assert _status(engine, second).status == "ready"


# --- Assignment by push ------------------------------------------------------------


def test_a_ready_task_is_offered_to_an_idle_worker_of_its_team(engine: Engine, team: Team) -> None:
    task_id = _task(engine, team, title="Fix\nthe form")
    (offer,) = _assign(engine, team)
    assert offer.task_id == task_id
    assert offer.title == "Fix the form"
    assert offer.agent_name == "worker-1"
    assert offer.agent_email.endswith("@agents.swairm.invalid")
    task = _status(engine, task_id)
    assert (task.status, task.assignee_id) == ("assigned", team.worker_id)
    # Busy now: nothing more for this worker.
    _task(engine, team)
    assert _assign(engine, team) == []


def test_tasks_of_another_team_are_not_offered(engine: Engine, team: Team) -> None:
    with Session(engine) as db, db.begin():
        d = db.get_one(Daemon, team.daemon_id)
        other_manager = _agent(
            db, d, db.get_one(Project, team.project_id), "manager-2", "manager", None
        )
    _task(engine, team, manager=other_manager)
    assert _assign(engine, team) == []


@pytest.mark.parametrize("role", ["observer"])
def test_an_observers_agent_never_takes_a_task(
    client: TestClient, engine: Engine, role: str
) -> None:
    team = _team(engine, _daemon(client, "obs@example.org"), role=role)
    _task(engine, team)
    assert _assign(engine, team) == []


def test_inactive_projects_offer_nothing(engine: Engine, team: Team) -> None:
    _task(engine, team)
    with Session(engine) as db, db.begin():
        db.execute(update(Project).values(status="standby"))
    assert _assign(engine, team) == []


def test_the_daemons_answer_moves_only_its_own_offered_task(
    client: TestClient, engine: Engine, team: Team
) -> None:
    book = OfferBook()
    task_id = _task(engine, team)
    _assign(engine, team, book)
    other = _team(engine, _daemon(client, "bob@example.org"))
    with Session(engine) as db, db.begin():
        assert not daemon_answered(db, other.daemon_id, task_id, False, book)
        assert daemon_answered(db, team.daemon_id, task_id, True, book)
        # Accepted already: a late refusal changes nothing.
        assert not daemon_answered(db, team.daemon_id, task_id, False, book)
    assert _status(engine, task_id).status == "in_progress"


def test_a_refused_task_goes_back_and_waits_before_the_same_worker(
    engine: Engine, team: Team
) -> None:
    book = OfferBook()
    task_id = _task(engine, team)
    _assign(engine, team, book)
    with Session(engine) as db, db.begin():
        assert daemon_answered(db, team.daemon_id, task_id, False, book)
    task = _status(engine, task_id)
    assert (task.status, task.assignee_id) == ("ready", None)
    assert _assign(engine, team, book) == []
    assert [o.task_id for o in _assign(engine, team, OfferBook())] == [task_id]


def test_an_unanswered_offer_expires(engine: Engine, team: Team) -> None:
    task_id = _task(engine, team)
    _assign(engine, team)
    with Session(engine) as db, db.begin():
        assert expire_offers(db) == 0
        later = datetime.now(UTC) + timedelta(seconds=task_lifecycle.OFFER_SECONDS + 1)
        assert expire_offers(db, later) == 1
    assert _status(engine, task_id).status == "ready"


def test_a_task_held_past_the_deadline_is_released_as_a_failed_attempt(
    engine: Engine, team: Team
) -> None:
    held = {"assignee_id": team.worker_id, "assignee_name": "worker-1"}
    first = _task(engine, team, status="in_progress", **held)
    last = _task(engine, team, status="in_progress", attempt_count=2, failure_count=2, **held)
    review = _task(engine, team, status="in_review", **held)
    margin = timedelta(seconds=task_lifecycle.WORK_DEADLINE_SECONDS)
    with Session(engine) as db, db.begin():
        assert release_overdue(db, datetime.now(UTC) + margin - timedelta(minutes=1)) == 0
        assert release_overdue(db, datetime.now(UTC) + margin + timedelta(seconds=1)) == 2
    task = _status(engine, first)
    assert (task.status, task.assignee_id, task.failure_count) == ("ready", None, 1)
    assert (_status(engine, last).status, _status(engine, review).status) == ("failed", "in_review")


def test_an_overdue_task_is_released_at_a_heartbeat(
    client: TestClient, engine: Engine, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_lifecycle, "WORK_DEADLINE_SECONDS", 0)
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    with client.websocket_connect(PATH, headers={"Authorization": f"Bearer {team.token}"}) as ws:
        ws.send_json(
            {"type": "hello", "protocol": protocol.PROTOCOL_VERSION, "daemon_version": "0"}
        )
        ws.receive_json()
        ws.send_json({"type": "ping"})
        ws.receive_json()
    assert _status(engine, task_id).failure_count == 1


def test_offers_go_out_at_the_heartbeat_and_acceptance_starts_the_work(
    client: TestClient, engine: Engine, team: Team
) -> None:
    task_id = _task(engine, team)
    with client.websocket_connect(PATH, headers={"Authorization": f"Bearer {team.token}"}) as ws:
        ws.send_json(
            {"type": "hello", "protocol": protocol.PROTOCOL_VERSION, "daemon_version": "0"}
        )
        ws.receive_json()
        ws.send_json({"type": "ping"})
        offer = protocol.parse_server_message(ws.receive_text())
        assert ws.receive_json() == {"type": "pong"}
        ws.send_json({"type": "report", "event": "task_accepted", "task_id": str(task_id)})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
    assert isinstance(offer, protocol.TaskOffer)
    assert offer.task_id == task_id
    assert _status(engine, task_id).status == "in_progress"


# --- Worker tools ------------------------------------------------------------------


def _report_failure(
    client: TestClient, team: Team, task_id: uuid.UUID, reason: str = "stuck"
) -> Any:
    response = client.post(
        MCP_PATH,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "report_failure", "arguments": {"reason": reason}},
        },
        headers={
            "Authorization": f"Bearer {team.token}",
            MCP_TASK_HEADER: str(task_id),
            "Accept": "application/json, text/event-stream",
        },
    )
    return response


def test_report_failure_counts_then_fails_after_max_attempts(
    client: TestClient, engine: Engine, team: Team
) -> None:
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    for attempt in (1, 2, 3):
        response = _report_failure(client, team, task_id)
        result = response.json()["result"]
        assert result["isError"] is False
        data = json.loads(result["content"][0]["text"])
        assert data["attempt_count"] == attempt
        task = _status(engine, task_id)
        if attempt < 3:
            assert (task.status, task.assignee_id) == ("ready", None)
            with Session(engine) as db, db.begin():
                db.execute(
                    update(Task)
                    .where(Task.id == task_id)
                    .values(
                        status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
                    )
                )
    assert (task.status, task.attempt_count, task.failure_count) == ("failed", 3, 3)
    with Session(engine) as db:
        messages = db.scalars(
            select(AuditEvent.details).where(AuditEvent.action == "task.failure_reported")
        ).all()
    assert messages == [{"message": "stuck"}] * 3


def test_report_failure_needs_the_work_right(client: TestClient, engine: Engine) -> None:
    team = _team(engine, _daemon(client, "obs@example.org"), role="observer")
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    result = _report_failure(client, team, task_id).json()["result"]
    assert result["isError"] is True
    assert _status(engine, task_id).status == "in_progress"


@pytest.mark.parametrize("reason", ["", "x" * 1001, "nul \x00", "bell \x07", "half \ud800"])
def test_report_failure_checks_its_reason(engine: Engine, team: Team, reason: str) -> None:
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    from swairm_server import agent_tools

    with Session(engine) as db, db.begin():
        caller = agent_tools.resolve_caller(db, team.token, task_id)
        assert caller is not None
        result = agent_tools.run_tool(db, caller, "report_failure", {"reason": reason})
    assert result == agent_tools.ToolError(agent_tools.REFUSED)
    assert _status(engine, task_id).attempt_count == 0
    # Refused, but audited.
    with Session(engine) as db:
        assert "agent_tool.denied" in db.scalars(select(AuditEvent.action)).all()


def test_the_final_work_moves_the_task_to_review(
    client: TestClient, engine: Engine, team: Team
) -> None:
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    headers = {"Authorization": f"Bearer {team.token}", "Content-Type": protocol.BUNDLE_MEDIA_TYPE}
    path = f"/api/daemon/tasks/{task_id}/work"
    assert client.put(path, content=BUNDLE, headers=headers).status_code == 204
    assert _status(engine, task_id).status == "in_progress"
    assert client.put(f"{path}?final=true", content=BUNDLE, headers=headers).status_code == 204
    task = _status(engine, task_id)
    assert (task.status, task.assignee_id) == ("in_review", team.worker_id)
    assert task.deliverable_ref == COMMIT
    # No longer held: more work for it is refused.
    assert client.put(path, content=BUNDLE + b"more", headers=headers).status_code == 404


def test_a_final_bundle_names_the_commit_to_approve(
    client: TestClient, engine: Engine, team: Team
) -> None:
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    headers = {"Authorization": f"Bearer {team.token}", "Content-Type": protocol.BUNDLE_MEDIA_TYPE}
    path = f"/api/daemon/tasks/{task_id}/work?final=true"
    other_branch = BUNDLE.replace(b"heads/task", b"heads/main")
    assert client.put(path, content=other_branch, headers=headers).status_code == 422
    assert _status(engine, task_id).status == "in_progress"


def test_submitting_the_same_work_again_succeeds_and_changes_nothing(
    client: TestClient, engine: Engine, team: Team
) -> None:
    """The first answer was lost: the daemon must not abandon work the server holds."""
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    headers = {"Authorization": f"Bearer {team.token}", "Content-Type": protocol.BUNDLE_MEDIA_TYPE}
    path = f"/api/daemon/tasks/{task_id}/work"

    def put(url: str, body: bytes = BUNDLE, token: str = team.token) -> int:
        bearer = {**headers, "Authorization": f"Bearer {token}"}
        return client.put(url, content=body, headers=bearer).status_code

    assert put(f"{path}?final=true") == 204
    with Session(engine) as db:
        events = db.scalars(select(AuditEvent.id)).all()
    assert put(f"{path}?final=true") == 204
    # The work-in-progress timer may fire before the agent submits again.
    assert put(path) == 204
    assert put(f"{path}?final=true", BUNDLE + b"other") == 404
    with Session(engine) as db:
        assert db.scalars(select(AuditEvent.id)).all() == events
    assert _status(engine, task_id).status == "in_review"
    # Another daemon learns nothing, even with the same work.
    stranger = _daemon(client, "bob@example.org")["token"]
    assert put(f"{path}?final=true", token=stranger) == 404
    # Neither the operator's lost right nor a revoked daemon is forgiven.
    for change, undo in (
        (update(Membership).values(role="observer"), update(Membership).values(role="owner")),
        (update(Daemon).values(revoked_at=Daemon.created_at), None),
    ):
        with Session(engine) as db, db.begin():
            db.execute(change)
        assert put(f"{path}?final=true") == 404
        if undo is not None:
            with Session(engine) as db, db.begin():
                db.execute(undo)


def test_returned_work_is_no_longer_acknowledged(
    client: TestClient, engine: Engine, team: Team
) -> None:
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    headers = {"Authorization": f"Bearer {team.token}", "Content-Type": protocol.BUNDLE_MEDIA_TYPE}
    path = f"/api/daemon/tasks/{task_id}/work"
    assert client.put(f"{path}?final=true", content=BUNDLE, headers=headers).status_code == 204
    # Once the review sent the task back, the old work is no longer acknowledged.
    with Session(engine) as db, db.begin():
        transition(db, db.get_one(Task, task_id), "ready", SYSTEM, "returned")
    assert client.put(f"{path}?final=true", content=BUNDLE, headers=headers).status_code == 404


def test_a_demoted_operators_agent_cannot_send_work(client: TestClient, engine: Engine) -> None:
    """An agent never has more rights than its operator: once observer, no more work."""
    team = _team(engine, _daemon(client, "obs@example.org"), role="observer")
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    headers = {"Authorization": f"Bearer {team.token}", "Content-Type": protocol.BUNDLE_MEDIA_TYPE}
    path = f"/api/daemon/tasks/{task_id}/work?final=true"
    assert client.put(path, content=BUNDLE, headers=headers).status_code == 404
    assert _status(engine, task_id).status == "in_progress"


def test_the_failure_reason_survives_a_failing_tool(
    engine: Engine, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swairm_server import agent_tools

    def broken(*args: object) -> str:
        raise RuntimeError

    monkeypatch.setattr(agent_tools, "lifecycle_report_failure", broken)
    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    with Session(engine) as db, db.begin():
        caller = agent_tools.resolve_caller(db, team.token, task_id)
        assert caller is not None
        result = agent_tools.run_tool(db, caller, "report_failure", {"reason": "stuck"})
    assert result == agent_tools.ToolError(agent_tools.FAILED)
    with Session(engine) as db:
        actions = db.scalars(
            select(AuditEvent.action)
            .where(AuditEvent.target == f"task:{task_id}")
            .order_by(AuditEvent.id)
        ).all()
    assert actions == ["agent_tool.called", "task.failure_reported", "agent_tool.failed"]
    assert _status(engine, task_id).status == "in_progress"


def test_report_failure_rechecks_the_task_under_its_lock(engine: Engine, team: Team) -> None:
    from swairm_server import agent_tools

    task_id = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    with Session(engine) as db, db.begin():
        caller = agent_tools.resolve_caller(db, team.token, task_id)
    assert caller is not None
    # Meanwhile the work was submitted.
    with Session(engine) as db, db.begin():
        db.execute(update(Task).where(Task.id == task_id).values(status="in_review"))
    with Session(engine) as db, db.begin():
        result = agent_tools.run_tool(db, caller, "report_failure", {"reason": "late"})
    assert result == agent_tools.ToolError(agent_tools.NOT_YOURS)
    task = _status(engine, task_id)
    assert (task.status, task.attempt_count) == ("in_review", 0)
