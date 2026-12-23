"""The server's MCP endpoint and its read tools, against the development database."""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session
from starlette.routing import Route

from swairm_server import agent_tools
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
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
from swairm_shared.protocol import MCP_PATH, MCP_TASK_HEADER
from swairm_shared.tools import Arguments
from tests.server.db.test_bundles import LIMITS, _assigned_task, _daemon

pytestmark = pytest.mark.db

ACCEPT = "application/json, text/event-stream"


@dataclass
class Setup:
    client: TestClient
    token: str
    daemon_id: str
    task_id: uuid.UUID
    project_id: uuid.UUID


@pytest.fixture
def setup(server_url: str, engine: Engine, tmp_path: Path) -> Iterator[Setup]:
    app = create_app(
        server_url, AuthSettings(registration="open", **LIMITS), BundleStore(tmp_path / "b")
    )
    with TestClient(app, base_url="https://testserver") as client:
        daemon = _daemon(client, "ada@example.org")
        task = _assigned_task(engine, daemon["id"])
        yield Setup(client, daemon["token"], daemon["id"], task.id, task.project_id)


def _post(
    setup: Setup,
    payload: dict[str, Any],
    *,
    token: str | None = None,
    task_id: uuid.UUID | str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    return setup.client.post(
        MCP_PATH,
        json=payload,
        headers={
            "Authorization": f"Bearer {setup.token if token is None else token}",
            MCP_TASK_HEADER: str(task_id or setup.task_id),
            "Accept": ACCEPT,
            **(headers or {}),
        },
    )


def _call(setup: Setup, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {}},
    }
    response = _post(setup, payload)
    assert response.status_code == 200
    result: dict[str, Any] = response.json()["result"]
    return result


def _data(result: dict[str, Any]) -> Any:
    assert result["isError"] is False
    return json.loads(result["content"][0]["text"])


def _audit(engine: Engine, project_id: uuid.UUID) -> list[tuple[str, Any]]:
    with Session(engine) as db:
        rows = db.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.project_id == project_id, AuditEvent.action.like("agent_tool.%"))
            .order_by(AuditEvent.id)
        ).all()
    return [(action, details) for action, details in rows]


def test_the_tools_are_listed(setup: Setup) -> None:
    response = _post(setup, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in response.json()["result"]["tools"]]
    assert names == [
        "get_my_task",
        "get_project_state",
        "report_failure",
        "take_events",
        "send_message",
        "read_messages",
        "report_progress",
        "escalate",
        "get_team",
        "get_task",
        "read_deliverable",
        "create_subtask",
        "assign_task",
        "review_deliverable",
        "resolve_failure",
        "propose_plan",
        "propose_reorganization",
        "request_approval",
        "write_logbook",
    ]


def test_get_my_task_returns_the_task_as_untrusted_data(setup: Setup, engine: Engine) -> None:
    with Session(engine) as db, db.begin():
        task = db.get_one(Task, setup.task_id)
        other = Task(project_id=task.project_id, title="dep", description="", status="done")
        db.add(other)
        db.flush()
        db.add(
            TaskDependency(project_id=task.project_id, task_id=task.id, depends_on_task_id=other.id)
        )
        other_id = other.id
    data = _data(_call(setup, "get_my_task"))
    assert data["task"]["task_id"] == str(setup.task_id)
    assert data["task"]["status"] == "in_progress"
    assert data["task"]["depends_on"] == [{"task_id": str(other_id), "status": "done"}]
    assert data["task"]["written_by_another_agent"] == {
        "title": "t",
        "description": "d",
        "feedback": None,
    }
    assert "data" in data["notice"]
    assert _audit(engine, setup.project_id) == [("agent_tool.called", {"tool": "get_my_task"})]


def test_get_project_state(setup: Setup, engine: Engine) -> None:
    data = _data(_call(setup, "get_project_state"))
    assert data["project"] == {"name": "p", "status": "active", "objective": "o"}
    me = {
        "agent_name": "worker-1",
        "agent_role": "worker",
        "reports_to": None,
        "operator_name": "ada",
    }
    assert data["me"] == me
    assert data["team"] == [me]
    assert data["task_counts"] == {"in_progress": 1}
    assert _audit(engine, setup.project_id) == [
        ("agent_tool.called", {"tool": "get_project_state"})
    ]


@pytest.mark.parametrize(
    ("tool", "arguments", "logged"),
    [("delete_project", {}, "unknown"), ("get_my_task", {"task_id": "x"}, "get_my_task")],
)
def test_unknown_tools_and_arguments_are_refused_and_audited(
    setup: Setup, engine: Engine, tool: str, arguments: dict[str, Any], logged: str
) -> None:
    result = _call(setup, tool, arguments)
    assert result["isError"] is True
    assert _audit(engine, setup.project_id) == [("agent_tool.denied", {"tool": logged})]


def test_an_operator_who_left_the_project_loses_their_agents_tools(
    setup: Setup, engine: Engine
) -> None:
    """An agent never has more rights than its operator."""
    bob = _daemon(setup.client, "bob@example.org")
    with Session(engine) as db, db.begin():
        lead = db.get_one(Daemon, uuid.UUID(bob["id"]))
        project = db.get_one(Project, setup.project_id)
        db.add(
            Membership(
                project_id=project.id,
                operator_id=lead.operator_id,
                operator_name=lead.operator_name,
                role="owner",
            )
        )
        project.lead_owner_id, project.lead_owner_name = lead.operator_id, lead.operator_name
        db.flush()
        db.execute(
            delete(Membership).where(
                Membership.project_id == project.id, Membership.operator_id != lead.operator_id
            )
        )
    result = _call(setup, "get_my_task")
    assert result["isError"] is True
    assert _audit(engine, setup.project_id) == [("agent_tool.denied", {"tool": "get_my_task"})]


def _caller(agent_role: str, operator_role: str | None) -> agent_tools.Caller:
    a, b, c, d, e = (uuid.uuid4() for _ in range(5))
    return agent_tools.Caller(a, b, c, d, e, "a", agent_role, operator_role)


def test_rules_cover_every_tool_and_deny_by_default() -> None:
    assert set(agent_tools.TOOL_RULES) == {tool.name for tool in agent_tools.TOOLS}
    assert set(agent_tools.HANDLERS) == set(agent_tools.TOOL_RULES)
    assert agent_tools.permitted(_caller("worker", "observer"), "get_my_task")
    assert not agent_tools.permitted(_caller("worker", "owner"), "merge_main")
    assert not agent_tools.permitted(_caller("worker", None), "get_my_task")
    assert not agent_tools.permitted(_caller("stranger", "owner"), "get_my_task")


@pytest.mark.parametrize("token", ["", "x" * 200, "not-a-token"])
def test_bad_tokens_are_not_found(setup: Setup, token: str) -> None:
    response = _post(setup, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=token)
    assert response.status_code == 404


@pytest.mark.parametrize("task_id", ["", "not-a-uuid", str(uuid.uuid4())])
def test_unknown_tasks_are_not_found(setup: Setup, task_id: str) -> None:
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert _post(setup, payload, task_id=task_id or " ").status_code == 404


def test_another_daemons_task_is_not_found(setup: Setup, engine: Engine) -> None:
    other = _daemon(setup.client, "bob@example.org")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert _post(setup, payload, token=other["token"]).status_code == 404


def test_a_revoked_daemon_is_refused(setup: Setup, engine: Engine) -> None:
    with Session(engine) as db, db.begin():
        db.execute(update(Daemon).values(revoked_at=Daemon.created_at))
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert _post(setup, payload).status_code == 404


@pytest.mark.parametrize("status", ["ready", "in_review", "done", "cancelled"])
def test_inactive_tasks_are_not_found(setup: Setup, engine: Engine, status: str) -> None:
    with Session(engine) as db, db.begin():
        db.execute(update(Task).where(Task.id == setup.task_id).values(status=status))
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert _post(setup, payload).status_code == 404


def test_browsers_are_refused(setup: Setup) -> None:
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert _post(setup, payload, headers={"Origin": "https://evil.example"}).status_code == 403


def test_only_post_is_served(setup: Setup) -> None:
    assert setup.client.get(MCP_PATH).status_code == 405


def test_calls_are_rate_limited_per_daemon(setup: Setup) -> None:
    app = setup.client.app
    assert isinstance(app, FastAPI)
    route = next(r for r in app.router.routes if isinstance(r, Route) and r.path == MCP_PATH)
    endpoint = route.app
    assert isinstance(endpoint, agent_tools.McpEndpoint)
    endpoint.per_daemon.limit = 2
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    codes = [_post(setup, payload).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_oversized_requests_are_refused(setup: Setup) -> None:
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"x": "a" * 70_000}}
    assert _post(setup, payload).status_code == 413


def test_a_failing_tool_answers_a_generic_error(
    setup: Setup, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(db: Session, caller: agent_tools.Caller, arguments: object) -> dict[str, Any]:
        raise RuntimeError("secret database detail")

    monkeypatch.setitem(agent_tools.HANDLERS, "get_my_task", (Arguments, broken))
    result = _call(setup, "get_my_task")
    assert result["isError"] is True
    assert "secret" not in result["content"][0]["text"]
    assert _audit(engine, setup.project_id) == [
        ("agent_tool.called", {"tool": "get_my_task"}),
        ("agent_tool.failed", {"tool": "get_my_task"}),
    ]


def test_a_failing_tools_own_writes_are_undone_and_its_call_stays_recorded(
    setup: Setup, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(db: Session, caller: agent_tools.Caller, arguments: object) -> dict[str, Any]:
        db.execute(update(Task).where(Task.id == caller.task_id).values(title="half done"))
        # The database refuses this status, after the first write.
        db.execute(update(Task).where(Task.id == caller.task_id).values(status="nonsense"))
        return {}

    monkeypatch.setitem(agent_tools.HANDLERS, "get_my_task", (Arguments, broken))
    assert _call(setup, "get_my_task")["isError"] is True
    with Session(engine) as db:
        assert db.scalars(select(Task.title).where(Task.id == setup.task_id)).one() != "half done"
    assert [action for action, _ in _audit(engine, setup.project_id)] == [
        "agent_tool.called",
        "agent_tool.failed",
    ]


def test_a_call_that_cannot_be_audited_does_not_run(
    setup: Setup, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: no audit event, no tool."""
    ran: list[str] = []

    def unaudited(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit log unavailable")

    def tool(db: Session, caller: agent_tools.Caller, arguments: object) -> dict[str, Any]:
        ran.append("tool")
        return {}

    monkeypatch.setattr(agent_tools, "record_event", unaudited)
    monkeypatch.setitem(agent_tools.HANDLERS, "get_my_task", (Arguments, tool))
    result = _call(setup, "get_my_task")
    assert result["isError"] is True
    assert ran == []


def test_the_team_is_capped_and_the_caller_always_listed(
    setup: Setup, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_TEAM_LISTED", 1)
    with Session(engine) as db, db.begin():
        mine = db.scalars(
            select(ProjectAgent).where(ProjectAgent.project_id == setup.project_id)
        ).one()
        agent = db.get_one(Agent, mine.agent_id)
        # An older teammate: the caller falls beyond the cap.
        other = Agent(
            operator_id=agent.operator_id,
            operator_name=agent.operator_name,
            daemon_id=agent.daemon_id,
            name="director",
            runtime="claude-code",
        )
        db.add(other)
        db.flush()
        db.add(
            ProjectAgent(
                project_id=setup.project_id,
                agent_id=other.id,
                agent_name="director",
                agent_role="director",
                created_at=mine.created_at - timedelta(days=1),
            )
        )
    data = _data(_call(setup, "get_project_state"))
    assert [m["agent_name"] for m in data["team"]] == ["director"]
    assert data["team_truncated"] is True
    assert data["me"]["agent_name"] == "worker-1"
