"""Team channels and the director's logbook, against the development database (issue #28)."""

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from swairm_server import agent_tools, messaging
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.db.models import AuditEvent, Daemon, Membership, Message, ProjectAgent, Task
from swairm_shared.protocol import MCP_TASK_HEADER
from tests.server.db.test_agents import World, make_world
from tests.server.db.test_bundles import LIMITS, _daemon
from tests.server.db.test_management import Manager, _add_agent, _post
from tests.server.db.test_task_lifecycle import Team, _task, _team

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


class Worker(Manager):
    """Calls the tools for the worker's task."""

    def __init__(self, client: TestClient, team: Team, task_id: uuid.UUID) -> None:
        super().__init__(client, team)
        self.task_id = task_id

    def raw(self, tool: str, **arguments: Any) -> Any:
        headers = {MCP_TASK_HEADER: str(self.task_id)}
        return _post(self.client, self.team.token, headers, tool, **arguments)


def _worker(client: TestClient, engine: Engine, team: Team, agent: uuid.UUID) -> Worker:
    task_id = _task(engine, team, status="in_progress", assignee_id=agent, assignee_name="w")
    return Worker(client, team, task_id)


def _texts(answer: Any) -> list[str]:
    return [m["written_by_another_agent"]["content"] for m in answer["messages"]]


def test_a_team_talks_in_its_own_channel(client: TestClient, engine: Engine, team: Team) -> None:
    manager, worker = Manager(client, team), _worker(client, engine, team, team.worker_id)
    manager.ok("send_message", team="mine", content="Start with the model")
    worker.ok("send_message", content="Done")
    for reader, which in ((manager, "mine"), (worker, "superior")):
        answer = reader.ok("read_messages", channel="team", team=which)
        assert _texts(answer) == ["Done", "Start with the model"]
        assert answer["notice"] == agent_tools.UNTRUSTED_NOTICE
        # Who wrote what is the server's word, not the text's.
        assert [
            (m["sender_name"], m["sender_id"], m["sender_operator"], m["sender_leads_this_team"])
            for m in answer["messages"]
        ] == [
            ("worker-1", str(team.worker_id), "ada", False),
            ("manager-1", str(team.manager_id), "ada", True),
        ]
    with Session(engine) as db:
        events = db.scalars(select(AuditEvent).where(AuditEvent.action == "message.sent")).all()
        assert [e.actor_name for e in events] == ["manager-1", "worker-1"]
        assert "Done" not in str(events[1].details)


def test_other_teams_channels_are_out_of_reach(
    client: TestClient, engine: Engine, team: Team
) -> None:
    Manager(client, team).ok("send_message", team="mine", content="Ours")
    other = _add_agent(engine, team, "manager-2", "manager", None)
    stranger = _worker(client, engine, team, _add_agent(engine, team, "w-2", "worker", other))
    assert _texts(stranger.ok("read_messages", channel="team")) == []
    assert (
        _texts(Manager(client, team, other).ok("read_messages", channel="team", team="mine")) == []
    )
    # A worker leads no team; an agent without a superior is in none.
    for tool, arguments in (
        ("send_message", {"content": "x"}),
        ("read_messages", {"channel": "team"}),
    ):
        stranger.refused(tool, **arguments, team="mine")
        Manager(client, team).refused(tool, **arguments, team="superior")
    # Moved to another team, the agent changes channel.
    mover = _worker(client, engine, team, team.worker_id)
    assert _texts(mover.ok("read_messages", channel="team")) == ["Ours"]
    with Session(engine) as db, db.begin():
        db.execute(
            update(ProjectAgent)
            .where(ProjectAgent.id == team.worker_id)
            .values(reports_to_id=other)
        )
    assert _texts(mover.ok("read_messages", channel="team")) == []


def test_only_the_director_writes_the_logbook_and_all_read_it(
    client: TestClient, engine: Engine, team: Team
) -> None:
    director = Manager(client, team, _add_agent(engine, team, "director", "director", None))
    manager, worker = Manager(client, team), _worker(client, engine, team, team.worker_id)
    director.ok("write_logbook", content="We start with the model: the API needs it")
    for other in (manager, worker):
        other.refused("write_logbook", content="x")
        answer = other.ok("read_messages", channel="logbook")
        assert _texts(answer) == ["We start with the model: the API needs it"]
        assert answer["messages"][0]["sender_name"] == "director"


def test_messages_are_limited(
    client: TestClient, engine: Engine, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = Manager(client, team)
    for content in ("", " ", "x" * 2001, "a\u0000b"):
        manager.refused("send_message", team="mine", content=content)
    manager.ok("send_message", team="mine", content="x" * 2000)
    monkeypatch.setattr(messaging, "MAX_PER_HOUR", 2)
    manager.ok("send_message", team="mine", content="2")
    assert "too many" in manager.refused("send_message", team="mine", content="3")
    # The limit is per agent.
    _worker(client, engine, team, team.worker_id).ok("send_message", content="4")


def test_older_messages_are_read_page_by_page(
    client: TestClient, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(messaging, "MAX_LISTED", 2)
    manager = Manager(client, team)
    for n in range(3):
        manager.ok("send_message", team="mine", content=str(n))
    page = manager.ok("read_messages", channel="team", team="mine")
    assert _texts(page) == ["2", "1"]
    last = page["messages"][-1]["message_id"]
    older = manager.ok("read_messages", channel="team", team="mine", before=last)
    assert _texts(older) == ["0"]


def test_writing_needs_the_operators_right_and_a_task_still_held(
    client: TestClient, engine: Engine, team: Team
) -> None:
    worker = _worker(client, engine, team, team.worker_id)
    with Session(engine) as db, db.begin():
        db.execute(update(Membership).values(role="observer"))
    worker.refused("send_message", content="x")
    worker.ok("read_messages", channel="team")
    with Session(engine) as db, db.begin():
        db.execute(update(Membership).values(role="owner"))
        db.execute(update(Task).values(status="in_review"))
    assert worker.raw("send_message", content="x").status_code == 404
    with Session(engine) as db:
        assert db.scalars(select(Message)).all() == []


def test_a_right_lost_while_waiting_stops_a_read_too(
    client: TestClient, engine: Engine, team: Team
) -> None:
    """The caller was resolved, then its operator left the project."""
    worker = _worker(client, engine, team, team.worker_id)
    with Session(engine) as db, db.begin():
        caller = agent_tools.resolve_caller(db, team.token, worker.task_id)
    assert caller is not None
    with Session(engine) as db, db.begin():
        db.execute(update(Daemon).values(revoked_at=func.now()))
    with Session(engine) as db, db.begin():
        answer = agent_tools.run_tool(db, caller, "read_messages", {"channel": "team"})
    assert isinstance(answer, agent_tools.ToolError)


@pytest.mark.parametrize("statement", ["UPDATE message SET content = 'x'", "DELETE FROM message"])
@pytest.mark.usefixtures("server_url")
def test_the_server_cannot_rewrite_a_message(engine: Engine, statement: str) -> None:
    with engine.connect() as connection:
        connection.execute(text("SET ROLE swairm_app"))
        with pytest.raises(ProgrammingError, match="permission denied"):
            connection.execute(text(statement))


def test_members_read_every_channel(server_url: str, engine: Engine) -> None:
    with make_world(server_url) as world:
        _members_read(world, engine)


def _members_read(world: World, engine: Engine) -> None:
    director = uuid.UUID(world.director())
    with Session(engine) as db, db.begin():
        for channel, team_id in (("logbook", None), ("team", director)):
            db.add(
                Message(
                    project_id=uuid.UUID(world.project),
                    channel=channel,
                    sender_id=director,
                    sender_name="director",
                    team_id=team_id,
                    content=channel,
                )
            )
    url = f"/api/projects/{world.project}/messages"
    for channel in ("logbook", "team"):
        answer = world.api.call(world.users["oda"], "GET", f"{url}?channel={channel}")
        assert [(m["written_by_an_agent"], m["sender_operator"]) for m in answer.json()] == [
            (channel, "ada")
        ]
    assert world.api.call(world.users["oda"], "GET", url).status_code == 422
    assert world.api.call(world.users["sam"], "GET", f"{url}?channel=team").status_code == 404
