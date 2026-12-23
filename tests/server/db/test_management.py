"""Directors' and managers' tools, against the development database (issue #27)."""

import json
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from swairm_server import agent_tools, management
from swairm_server.app import create_app
from swairm_server.audit import lock_chain
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.db.models import (
    Approval,
    AuditEvent,
    Daemon,
    Membership,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_server.task_lifecycle import SYSTEM, promote_ready, transition
from swairm_shared.protocol import MCP_AGENT_HEADER, MCP_PATH, MCP_TASK_HEADER
from tests.server.db.test_bundles import COMMIT, LIMITS, _daemon
from tests.server.db.test_task_lifecycle import Team, _agent, _assign, _status, _task, _team

pytestmark = pytest.mark.db

WRITES = (
    "create_subtask",
    "assign_task",
    "review_deliverable",
    "resolve_failure",
    "propose_plan",
    "propose_reorganization",
    "request_approval",
)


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


def _post(client: TestClient, token: str, headers: dict[str, str], tool: str, **a: Any) -> Any:
    return client.post(
        MCP_PATH,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": a},
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            **headers,
        },
    )


class Manager:
    """Calls the tools as one of the team's agents, the manager by default."""

    def __init__(self, client: TestClient, team: Team, agent: uuid.UUID | None = None) -> None:
        self.client, self.team, self.agent = client, team, agent or team.manager_id

    def raw(self, tool: str, **arguments: Any) -> Any:
        headers = {MCP_AGENT_HEADER: str(self.agent)}
        return _post(self.client, self.team.token, headers, tool, **arguments)

    def ok(self, tool: str, **arguments: Any) -> Any:
        result = self.raw(tool, **arguments).json()["result"]
        assert result["isError"] is False, result
        return json.loads(result["content"][0]["text"])

    def refused(self, tool: str, **arguments: Any) -> str:
        result = self.raw(tool, **arguments).json()["result"]
        assert result["isError"] is True, result
        return str(result["content"][0]["text"])


@pytest.fixture
def manager(client: TestClient, team: Team) -> Manager:
    return Manager(client, team)


def _add_agent(engine: Engine, team: Team, name: str, role: str, boss: Any) -> uuid.UUID:
    with Session(engine) as db, db.begin():
        return _agent(
            db,
            db.get_one(Daemon, team.daemon_id),
            db.get_one(Project, team.project_id),
            name,
            role,
            boss,
        )


def _done(engine: Engine, *task_ids: uuid.UUID | str) -> None:
    for task_id in task_ids:
        with Session(engine) as db, db.begin():
            task = db.get_one(Task, uuid.UUID(str(task_id)))
            task.status = "in_review"
            transition(db, task, "done", SYSTEM)


# --- Who calls -----------------------------------------------------------------------


def test_only_the_daemon_running_a_superior_speaks_for_it(
    client: TestClient, engine: Engine, team: Team
) -> None:
    other = _daemon(client, "bob@example.org")["token"]
    mine = {MCP_AGENT_HEADER: str(team.manager_id)}
    worker = {MCP_AGENT_HEADER: str(team.worker_id)}
    held = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    assert _post(client, team.token, mine, "get_team").status_code == 200
    for token, headers in (
        (other, mine),
        ("swd_unknown", mine),
        (team.token, worker),
        (team.token, {MCP_AGENT_HEADER: str(uuid.uuid4())}),
        (team.token, {MCP_AGENT_HEADER: "x"}),
        (team.token, {**mine, MCP_TASK_HEADER: str(held)}),
        (team.token, {}),
    ):
        assert _post(client, token, headers, "get_team").status_code == 404
    with Session(engine) as db, db.begin():
        db.execute(update(Daemon).values(revoked_at=Daemon.created_at))
    assert _post(client, team.token, mine, "get_team").status_code == 404


def test_tools_for_a_task_and_for_an_agent_do_not_mix(
    client: TestClient, engine: Engine, team: Team, manager: Manager
) -> None:
    held = _task(
        engine, team, status="in_progress", assignee_id=team.worker_id, assignee_name="worker-1"
    )
    for tool in ("get_team", *WRITES):
        answer = _post(client, team.token, {MCP_TASK_HEADER: str(held)}, tool).json()
        assert answer["result"]["isError"] is True
    manager.refused("report_failure", reason="x")
    manager.refused("get_my_task")
    assert manager.ok("get_project_state")["me"]["agent_name"] == "manager-1"


def test_an_agent_never_has_more_rights_than_its_operator(
    engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = str(_task(engine, team, status="failed"))
    with Session(engine) as db, db.begin():
        db.execute(update(Membership).values(role="observer"))
    assert manager.refused("resolve_failure", task_id=task_id, decision="retry") == (
        agent_tools.REFUSED
    )
    manager.ok("get_team")


@pytest.mark.parametrize("lost", ["operator_role", "agent_role", "daemon"])
def test_a_right_lost_while_waiting_for_the_lock_is_refused(
    engine: Engine, team: Team, manager: Manager, lost: str
) -> None:
    task_id = _task(engine, team, status="failed")
    answers: list[str] = []
    with Session(engine) as db, db.begin():
        lock_chain(db)
        waiting = threading.Thread(
            target=lambda: answers.append(
                manager.refused("resolve_failure", task_id=str(task_id), decision="retry")
            )
        )
        waiting.start()
        waiting.join(1)
        assert waiting.is_alive()
        if lost == "operator_role":
            db.execute(update(Membership).values(role="observer"))
        elif lost == "agent_role":
            db.execute(
                update(ProjectAgent)
                .where(ProjectAgent.id == team.manager_id)
                .values(agent_role="worker")
            )
        else:
            db.execute(update(Daemon).values(revoked_at=Daemon.created_at))
    waiting.join(10)
    assert answers == [agent_tools.REFUSED]
    assert _status(engine, task_id).status == "failed"


def test_writes_need_an_active_project(engine: Engine, team: Team, manager: Manager) -> None:
    task_id = str(_task(engine, team, status="failed"))
    with Session(engine) as db, db.begin():
        db.execute(update(Project).values(status="standby"))
    refusal = manager.refused("resolve_failure", task_id=task_id, decision="retry")
    assert refusal == agent_tools.INACTIVE
    manager.ok("get_task", task_id=task_id)


def test_other_teams_tasks_are_out_of_reach(engine: Engine, team: Team, manager: Manager) -> None:
    other = _add_agent(engine, team, "manager-2", "manager", None)
    theirs = _task(engine, team, status="failed", manager=other)
    draft = _task(engine, team, status="created", manager=None, parent_task_id=theirs)
    orphan = _task(engine, team, status="created", manager=None)
    for task_id in map(str, (theirs, draft, orphan, uuid.uuid4())):
        for tool, arguments in (
            ("get_task", {"task_id": task_id}),
            ("create_subtask", {"parent_task_id": task_id, "title": "t", "description": "d"}),
            ("assign_task", {"task_id": task_id, "assign_to": None}),
            ("review_deliverable", {"task_id": task_id, "decision": "accept"}),
            ("resolve_failure", {"task_id": task_id, "decision": "retry"}),
        ):
            assert management.NOT_FOUND in manager.refused(tool, **arguments)
    assert manager.ok("get_team")["tasks"] == []


def test_calls_are_audited_for_the_agent(engine: Engine, team: Team, manager: Manager) -> None:
    manager.refused("get_task", task_id=str(uuid.uuid4()))
    manager.refused("get_task", task_id="x")
    with Session(engine) as db:
        rows = db.execute(
            select(AuditEvent.action, AuditEvent.target, AuditEvent.actor_name)
            .where(AuditEvent.action.like("agent_tool.%"))
            .order_by(AuditEvent.id)
        ).all()
    target = f"project_agent:{team.manager_id}"
    assert [tuple(row) for row in rows] == [
        ("agent_tool.called", target, "manager-1"),
        ("agent_tool.denied", target, "manager-1"),
    ]


def test_no_tool_merges_deletes_or_changes_people_or_the_goal() -> None:
    assert set(agent_tools.TOOL_RULES) == {
        "get_my_task",
        "get_project_state",
        "report_failure",
        "get_team",
        "get_task",
        "read_deliverable",
        "take_events",
        "send_message",
        "read_messages",
        "write_logbook",
        "report_progress",
        "escalate",
        *WRITES,
    }


# --- Splitting and publishing --------------------------------------------------------


def test_a_task_is_split_worked_on_and_finished(
    engine: Engine, team: Team, manager: Manager
) -> None:
    parent = _task(engine, team, failure_count=2)
    first = manager.ok(
        "create_subtask", parent_task_id=str(parent), title="First", description="d"
    )["task_id"]
    second = manager.ok(
        "create_subtask",
        parent_task_id=str(parent),
        title="Second",
        description="d",
        depends_on=[first],
    )["task_id"]
    # Drafts are nobody's work yet, and the split task is no longer offered.
    assert _assign(engine, team) == []
    assert [t["published"] for t in manager.ok("get_team")["tasks"]] == [True, False, False]
    # The count goes on (ADR 0007).
    assert _status(engine, uuid.UUID(first)).failure_count == 2
    assert manager.ok("assign_task", task_id=first, assign_to=None)["status"] == "ready"
    assert manager.ok("assign_task", task_id=second, assign_to=None)["status"] == "created"
    assert [str(o.task_id) for o in _assign(engine, team)] == [first]
    _done(engine, first)
    assert _status(engine, uuid.UUID(second)).status == "ready"
    assert _status(engine, parent).status == "ready"
    _done(engine, second)
    finished = _status(engine, parent)
    assert finished.status == "done"
    assert finished.completed_at is not None


def test_subtasks_wait_for_their_parents_dependencies(
    engine: Engine, team: Team, manager: Manager
) -> None:
    before = _task(engine, team, status="in_review")
    parent = _task(engine, team, status="created")
    with Session(engine) as db, db.begin():
        db.add(
            TaskDependency(project_id=team.project_id, task_id=parent, depends_on_task_id=before)
        )
    child = manager.ok("create_subtask", parent_task_id=str(parent), title="t", description="d")[
        "task_id"
    ]
    assert manager.ok("assign_task", task_id=child, assign_to=None)["status"] == "created"
    _done(engine, before)
    assert _status(engine, uuid.UUID(child)).status == "ready"


def test_cancelled_subtasks_do_not_finish_or_block_their_parent(engine: Engine, team: Team) -> None:
    parent = _task(engine, team)
    children = [_task(engine, team, parent_task_id=parent) for _ in range(2)]
    for child in children:
        with Session(engine) as db, db.begin():
            transition(db, db.get_one(Task, child), "cancelled", SYSTEM)
    assert _status(engine, parent).status == "ready"
    assert [o.task_id for o in _assign(engine, team)] == [parent]


def test_what_cannot_be_split(
    engine: Engine, team: Team, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def split(parent: Any, **extra: Any) -> str:
        arguments = {"parent_task_id": str(parent), "title": "t", "description": "d", **extra}
        return manager.refused("create_subtask", **arguments)

    held = {"assignee_id": team.worker_id, "assignee_name": "worker-1"}
    assert "in_progress" in split(_task(engine, team, status="in_progress", **held))
    parent = _task(engine, team)
    stranger = _task(engine, team)
    assert "same parent" in split(parent, depends_on=[str(stranger)])
    assert "same parent" in split(parent, depends_on=[str(parent)])
    draft = _task(engine, team, status="created", manager=None, parent_task_id=parent)
    assert "draft" in split(draft)
    monkeypatch.setattr(management, "MAX_NESTING", 2)
    nested = _task(engine, team, parent_task_id=parent)
    assert "nested" in split(nested)
    monkeypatch.setattr(management, "MAX_SUBTASKS", 2)
    assert "at most 2" in split(parent)
    monkeypatch.setattr(management, "MAX_OPEN_TASKS", 3)
    assert "too many" in split(stranger)


def test_a_task_is_reserved_for_one_worker(engine: Engine, team: Team, manager: Manager) -> None:
    second = _add_agent(engine, team, "worker-2", "worker", team.manager_id)
    task_id = _task(engine, team)
    manager.ok("assign_task", task_id=str(task_id), assign_to=str(second))
    (offer,) = _assign(engine, team)
    assert (offer.task_id, offer.agent_name) == (task_id, "worker-2")


def test_a_task_is_delegated_to_a_manager_below(
    client: TestClient, engine: Engine, team: Team, manager: Manager
) -> None:
    below = _add_agent(engine, team, "manager-2", "manager", team.manager_id)
    task_id = str(_task(engine, team))
    manager.ok("assign_task", task_id=task_id, assign_to=str(below))
    assert management.NOT_FOUND in manager.refused("get_task", task_id=task_id)
    assert Manager(client, team, below).ok("get_task", task_id=task_id)["task"]["published"]


def test_assignments_stay_within_the_team_and_its_size(
    client: TestClient, engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = str(_task(engine, team))
    other = _add_agent(engine, team, "manager-2", "manager", None)
    foreign = _add_agent(engine, team, "worker-9", "worker", other)
    for target in (foreign, other, team.manager_id, uuid.uuid4()):
        refusal = manager.refused("assign_task", task_id=task_id, assign_to=str(target))
        assert "direct reports" in refusal
    _add_agent(engine, team, "worker-2", "worker", team.manager_id)
    with Session(engine) as db, db.begin():
        db.execute(update(Project).values(max_direct_reports=1))
    assert "larger" in manager.refused("assign_task", task_id=task_id, assign_to=None)


def test_a_split_or_active_task_is_not_assigned(
    engine: Engine, team: Team, manager: Manager
) -> None:
    parent = _task(engine, team)
    _task(engine, team, status="created", manager=None, parent_task_id=parent)
    assert "split" in manager.refused("assign_task", task_id=str(parent), assign_to=None)
    review = str(_task(engine, team, status="in_review"))
    assert "in_review" in manager.refused("assign_task", task_id=review, assign_to=None)


# --- Reviewing and resolving ---------------------------------------------------------


def _in_review(engine: Engine, team: Team, author: uuid.UUID | None = None) -> uuid.UUID:
    return _task(
        engine,
        team,
        status="in_review",
        assignee_id=author or team.worker_id,
        assignee_name="worker-1",
        deliverable_ref=COMMIT,
    )


def test_accepted_work_waits_for_a_human(engine: Engine, team: Team, manager: Manager) -> None:
    """Fail closed: a deliverable the server cannot analyse is sensitive (S7)."""
    task_id = _in_review(engine, team)
    answer = manager.ok("review_deliverable", task_id=str(task_id), decision="accept")
    assert answer["status"] == "awaiting_approval"
    assert _status(engine, task_id).requires_human_approval is True
    with Session(engine) as db:
        approval = db.get_one(Approval, uuid.UUID(answer["approval_id"]))
        assert (approval.kind, approval.decision) == ("sensitive_action", "pending")
        assert (approval.commit_sha, approval.matched_rules) == (COMMIT, ["S7"])
        assert approval.task_id == task_id
    # Deciding again is not possible: it is a human's turn.
    manager.refused("review_deliverable", task_id=str(task_id), decision="accept")


def test_work_without_a_known_commit_is_not_accepted(
    engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = _in_review(engine, team)
    with Session(engine) as db, db.begin():
        db.execute(update(Task).values(deliverable_ref=None))
    manager.refused("review_deliverable", task_id=str(task_id), decision="accept", comment="ok")
    task = _status(engine, task_id)
    assert (task.status, task.feedback, task.requires_human_approval) == ("in_review", None, False)


def test_returned_work_goes_back_with_its_comment(
    client: TestClient, engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = _in_review(engine, team)
    manager.refused("review_deliverable", task_id=str(task_id), decision="return")
    manager.ok("review_deliverable", task_id=str(task_id), decision="return", comment="Add a test")
    task = _status(engine, task_id)
    assert (task.status, task.failure_count, task.attempt_count) == ("ready", 1, 0)
    _assign(engine, team)
    mine = _post(client, team.token, {MCP_TASK_HEADER: str(task_id)}, "get_my_task").json()
    data = json.loads(mine["result"]["content"][0]["text"])
    assert data["task"]["written_by_another_agent"]["feedback"] == "Add a test"


def test_no_agent_reviews_its_own_work(engine: Engine, team: Team, manager: Manager) -> None:
    own = _in_review(engine, team, team.manager_id)
    assert "own work" in manager.refused("review_deliverable", task_id=str(own), decision="accept")
    assert _status(engine, own).status == "in_review"


def test_a_failed_task_is_retried_with_a_new_round(
    engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = _task(engine, team, status="failed", attempt_count=3, failure_count=3)
    manager.ok("resolve_failure", task_id=str(task_id), decision="retry", comment="Try X")
    task = _status(engine, task_id)
    assert (task.status, task.attempt_count, task.failure_count) == ("ready", 0, 3)
    assert (task.feedback, task.completed_at) == ("Try X", None)


def test_a_retry_drops_the_comment_written_for_a_superior(
    engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = _task(engine, team, status="failed", feedback="For my superior only")
    manager.ok("resolve_failure", task_id=str(task_id), decision="retry")
    assert _status(engine, task_id).feedback is None


def test_get_team_says_when_tasks_are_left_out(
    engine: Engine, team: Team, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(management, "MAX_LISTED_TASKS", 2)
    for expected in (False, False, True):
        _task(engine, team)
        answer = manager.ok("get_team")
        assert answer["tasks_truncated"] is expected
    assert len(answer["tasks"]) == 2


def test_a_failed_task_is_split(engine: Engine, team: Team, manager: Manager) -> None:
    task_id = _task(engine, team, status="failed", failure_count=3)
    part = {"title": "t", "description": "d"}
    manager.refused("resolve_failure", task_id=str(task_id), decision="split", subtasks=[part])
    manager.refused("resolve_failure", task_id=str(task_id), decision="retry", subtasks=[part] * 2)
    created = manager.ok(
        "resolve_failure", task_id=str(task_id), decision="split", subtasks=[part] * 2
    )["subtasks"]
    assert [_status(engine, uuid.UUID(c)).failure_count for c in created] == [3, 3]
    # Split already: retrying it as well would do the work twice.
    assert "split" in manager.refused("resolve_failure", task_id=str(task_id), decision="retry")
    _done(engine, *created)
    assert _status(engine, task_id).status == "done"


def test_a_failed_task_is_handed_over_to_the_superior(
    client: TestClient, engine: Engine, team: Team, manager: Manager
) -> None:
    task_id = str(_task(engine, team, status="failed"))
    arguments = {"task_id": task_id, "decision": "escalate", "comment": "Beyond us"}
    boss = _add_agent(engine, team, "director", "director", None)
    with Session(engine) as db, db.begin():
        db.execute(
            update(ProjectAgent)
            .where(ProjectAgent.id == team.manager_id)
            .values(reports_to_id=boss)
        )
    manager.ok("resolve_failure", **arguments)
    assert management.NOT_FOUND in manager.refused("get_task", task_id=task_id)
    task = Manager(client, team, boss).ok("get_task", task_id=task_id)["task"]
    assert task["written_by_another_agent"]["feedback"] == "Beyond us"


def test_a_demoted_manager_loses_its_tools_at_once(engine: Engine, team: Team) -> None:
    """Placed as a worker after the caller was resolved: read again when the tool runs."""
    with Session(engine) as db, db.begin():
        caller = agent_tools.resolve_superior(db, team.token, team.manager_id)
    assert caller is not None
    with Session(engine) as db, db.begin():
        db.execute(
            update(ProjectAgent)
            .where(ProjectAgent.id == team.manager_id)
            .values(agent_role="worker")
        )
    with Session(engine) as db, db.begin():
        result = agent_tools.run_tool(db, caller, "get_team", {})
    assert result == agent_tools.ToolError(agent_tools.REFUSED)


def test_promotion_follows_nested_parents_in_one_pass(engine: Engine, team: Team) -> None:
    top = _task(engine, team, status="created")
    middle = _task(engine, team, status="created", parent_task_id=top)
    leaf = _task(engine, team, status="created", parent_task_id=middle)
    with Session(engine) as db, db.begin():
        assert promote_ready(db, [team.project_id]) == 3
    assert _status(engine, leaf).status == "ready"
