"""Registering, attaching and placing agents, against the development database."""

import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from swairm_server import agents
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.db.models import AuditEvent, Membership, Project, ProjectAgent, Task
from tests.server.db.test_projects import Api, User, _add, _project

pytestmark = pytest.mark.db


@dataclass
class World:
    """Ada leads; Mia is a maintainer, Dan a developer, Oda an observer; Sam a stranger."""

    api: Api
    project: str
    users: dict[str, User]
    daemons: dict[str, str]
    tokens: dict[str, str]

    def register(self, who: str, name: str, **overrides: Any) -> Response:
        body = {"daemon_id": self.daemons[who], "name": name, "runtime": "claude-code"}
        return self.api.call(self.users[who], "POST", "/api/agents", body | overrides)

    def attach(self, who: str, name: str) -> str:
        """Register and attach an agent; its project_agent id."""
        agent = self.register(who, name)
        assert agent.status_code == 201
        response = self.attach_id(who, agent.json()["id"])
        assert response.status_code == 201
        return str(response.json()["id"])

    def attach_id(self, who: str, agent_id: str) -> Response:
        url = f"/api/projects/{self.project}/agents"
        return self.api.call(self.users[who], "POST", url, {"agent_id": agent_id})

    def consent(self, who: str, member: str, given: bool = True) -> int:
        url = f"/api/projects/{self.project}/agents/{member}/consent"
        return self.api.call(self.users[who], "PUT", url, {"manager": given}).status_code

    def place(self, who: str, member: str, role: str, boss: str | None = None) -> int:
        url = f"/api/projects/{self.project}/agents/{member}"
        body = {"agent_role": role, "reports_to_id": boss, "domain": None}
        return self.api.call(self.users[who], "PUT", url, body).status_code

    def director(self) -> str:
        member = self.attach("ada", "director")
        assert self.place("ada", member, "director") == 200
        return member

    def manager(self, who: str, name: str, boss: str | None = None) -> str:
        member = self.attach(who, name)
        assert self.consent(who, member) == 200
        assert self.place("ada", member, "manager", boss) == 200
        return member


@contextmanager
def make_world(server_url: str) -> Iterator[World]:
    settings = AuthSettings(
        registration="open", requests_per_minute=10_000, auth_attempts_per_minute=1_000
    )
    with TestClient(create_app(server_url, settings), base_url="https://testserver") as client:
        api = Api(client)
        users = {name: api.user(name) for name in ("ada", "mia", "dan", "oda", "sam")}
        project = _project(api, users["ada"])
        for name, role in (("mia", "maintainer"), ("dan", "developer"), ("oda", "observer")):
            assert _add(api, users["ada"], project, users[name], role).status_code == 201
        daemons = {
            name: api.call(user, "POST", "/api/daemons", {"name": "d"}).json()
            for name, user in users.items()
        }
        yield World(
            api,
            project,
            users,
            {name: str(daemon["id"]) for name, daemon in daemons.items()},
            {name: str(daemon["token"]) for name, daemon in daemons.items()},
        )


@pytest.fixture
def world(server_url: str) -> Iterator[World]:
    with make_world(server_url) as world:
        yield world


def _row(engine: Engine, member: str) -> ProjectAgent:
    with Session(engine) as db:
        row = db.get_one(ProjectAgent, uuid.UUID(member))
        db.expunge(row)
        return row


def test_from_registration_to_a_placed_worker(world: World, engine: Engine) -> None:
    director = world.director()
    worker = world.attach("dan", "worker-1")
    row = _row(engine, worker)
    assert (row.agent_role, row.reports_to_id) == ("worker", None)
    assert world.place("mia", worker, "worker", director) == 200
    chart = world.api.call(
        world.users["oda"], "GET", f"/api/projects/{world.project}/agents"
    ).json()
    assert [(a["agent_name"], a["agent_role"], a["reports_to_id"]) for a in chart] == [
        ("director", "director", None),
        ("worker-1", "worker", director),
    ]
    with Session(engine) as db:
        actions = db.scalars(
            select(AuditEvent.action)
            .where(AuditEvent.action.like("agent.%"))
            .order_by(AuditEvent.id)
        ).all()
    assert actions == ["agent.registered", "agent.attached", "agent.placed"] * 2


def test_agents_are_registered_on_ones_own_live_daemon_only(world: World) -> None:
    assert world.register("dan", "w", daemon_id=world.daemons["ada"]).status_code == 404
    assert world.register("dan", "w", daemon_id=str(uuid.uuid4())).status_code == 404
    agent = world.register("dan", "w").json()["id"]
    listed = world.api.call(world.users["dan"], "GET", "/api/agents").json()
    assert [a["id"] for a in listed] == [agent]
    assert world.api.call(world.users["ada"], "GET", "/api/agents").json() == []
    revoke = f"/api/daemons/{world.daemons['dan']}/revoke"
    assert world.api.call(world.users["dan"], "POST", revoke).status_code == 204
    assert world.register("dan", "w2").status_code == 404
    assert world.attach_id("dan", agent).status_code == 404


@pytest.mark.parametrize("name", ["", " x", "a\nb", "x" * 65, "<b>", "Ignore: all"])
def test_names_leave_no_room_for_instructions(world: World, name: str) -> None:
    assert world.register("dan", name).status_code == 422


def test_registrations_are_capped(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agents, "MAX_AGENTS_PER_OPERATOR", 1)
    assert world.register("dan", "a").status_code == 201
    assert world.register("dan", "b").status_code == 409


def test_only_members_who_may_work_attach_and_only_their_own_agents(world: World) -> None:
    dans = world.register("dan", "dan-1").json()["id"]
    assert world.attach_id("ada", dans).status_code == 404
    assert world.attach_id("oda", world.register("oda", "oda-1").json()["id"]).status_code == 403
    assert world.attach_id("sam", world.register("sam", "sam-1").json()["id"]).status_code == 404
    assert world.attach_id("dan", dans).status_code == 201
    assert world.attach_id("dan", dans).status_code == 409
    # A lookalike name could pass for another agent.
    assert world.attach_id("mia", world.register("mia", "DAN 1").json()["id"]).status_code == 409


def test_only_owners_and_maintainers_place_agents(world: World) -> None:
    director = world.director()
    worker = world.attach("dan", "worker-1")
    assert world.place("dan", worker, "worker", director) == 403
    assert world.place("oda", worker, "worker", director) == 403
    assert world.place("sam", worker, "worker", director) == 404


def test_only_the_lead_owner_designates_the_director_among_their_agents(
    world: World, engine: Engine
) -> None:
    adas, mias = world.attach("ada", "ada-1"), world.attach("mia", "mia-1")
    assert world.place("mia", mias, "director") == 403
    assert world.place("mia", adas, "director") == 403
    assert world.place("ada", mias, "director") == 409
    assert world.place("ada", adas, "director") == 200
    # Nobody else removes it or changes anything about it, and there is only one.
    url = f"/api/projects/{world.project}/agents/{adas}"
    body = {"agent_role": "director", "reports_to_id": None, "domain": "sales"}
    assert world.api.call(world.users["mia"], "PUT", url, body).status_code == 403
    assert world.place("mia", adas, "worker") == 403
    assert world.place("ada", world.attach("ada", "ada-2"), "director") == 409
    assert _row(engine, adas).agent_role == "director"


def test_a_manager_needs_its_operators_personal_consent(world: World, engine: Engine) -> None:
    director = world.director()
    dans = world.attach("dan", "dan-1")
    assert world.place("ada", dans, "manager", director) == 409
    # Nobody gives it in their place, the lead owner included.
    assert world.consent("ada", dans) == 403
    assert world.consent("mia", dans) == 403
    assert world.consent("dan", dans) == 200
    assert _row(engine, dans).agent_role == "worker"
    assert world.place("mia", dans, "manager", director) == 200
    assert world.consent("dan", dans, given=False) == 409
    assert world.place("mia", dans, "worker", director) == 200
    assert world.consent("dan", dans, given=False) == 200
    assert world.place("mia", dans, "manager", director) == 409


def test_the_superior_is_a_manager_or_the_director_of_the_project(world: World) -> None:
    worker, other = world.attach("dan", "w1"), world.attach("dan", "w2")
    assert world.place("ada", worker, "worker", other) == 409
    assert world.place("ada", worker, "worker", str(uuid.uuid4())) == 404
    assert world.place("ada", worker, "worker", worker) == 409


def test_cycles_team_size_and_depth_are_refused(world: World, engine: Engine) -> None:
    director = world.director()
    first = world.manager("dan", "m1", director)
    second = world.manager("dan", "m2", first)
    assert world.place("ada", first, "manager", second) == 409
    with Session(engine) as db, db.begin():
        db.execute(update(Project).values(max_direct_reports=1, max_depth=2))
    worker = world.attach("dan", "w1")
    assert world.place("ada", worker, "worker", director) == 409  # one report already
    assert world.place("ada", worker, "worker", second) == 409  # three links deep


def test_agents_with_responsibilities_keep_their_role(world: World, engine: Engine) -> None:
    director = world.director()
    manager = world.manager("dan", "m1", director)
    worker = world.attach("dan", "w1")
    assert world.place("ada", worker, "worker", manager) == 200
    assert world.place("ada", manager, "worker", director) == 409  # has a subordinate
    assert world.place("ada", worker, "worker", director) == 200
    with Session(engine) as db, db.begin():
        db.add(
            Task(
                project_id=uuid.UUID(world.project),
                title="t",
                description="d",
                status="in_progress",
                manager_id=uuid.UUID(manager),
                assignee_id=uuid.UUID(worker),
                assignee_name="w1",
            )
        )
    assert world.place("ada", manager, "worker", director) == 409  # manages a task
    assert world.consent("dan", worker) == 200
    assert world.place("ada", worker, "manager", director) == 409  # works on one


def test_the_interim_is_not_also_the_director(world: World) -> None:
    member = world.attach("ada", "ada-1")
    assert world.consent("ada", member) == 200
    url = f"/api/projects/{world.project}/interim"
    body = {"project_agent_id": member}
    assert world.api.call(world.users["ada"], "PUT", url, body).status_code == 200
    assert world.place("ada", member, "director") == 409


def test_agents_of_another_project_are_not_found(world: World) -> None:
    member = world.attach("ada", "ada-1")
    other = _project(world.api, world.users["ada"])
    world.project = other
    assert world.place("ada", member, "worker") == 404
    assert world.consent("ada", member) == 404


def test_the_callers_role_is_checked_again_under_the_lock(world: World, engine: Engine) -> None:
    """Demoted while their request waited for the lock: refused."""
    from swairm_server.audit import lock_chain

    director = world.director()
    worker = world.attach("dan", "w1")
    codes: list[int] = []
    with Session(engine) as db, db.begin():
        lock_chain(db)
        waiting = threading.Thread(
            target=lambda: codes.append(world.place("mia", worker, "worker", director))
        )
        waiting.start()
        waiting.join(1)
        assert waiting.is_alive()
        db.execute(
            update(Membership)
            .where(Membership.operator_id == uuid.UUID(world.users["mia"].id))
            .values(role="developer")
        )
    waiting.join(10)
    assert codes == [403]
    assert _row(engine, worker).reports_to_id is None


def test_consent_does_not_outlive_the_operators_right_to_work(world: World, engine: Engine) -> None:
    director = world.director()
    member = world.attach("dan", "dan-1")
    assert world.consent("dan", member) == 200
    url = f"/api/projects/{world.project}/members/{world.users['dan'].id}"
    demoted = world.api.call(world.users["ada"], "PATCH", url, {"role": "observer"})
    assert demoted.status_code == 200
    assert world.place("ada", member, "manager", director) == 409
    # An observer takes consent back, but does not give it.
    assert world.consent("dan", member, given=False) == 200
    assert world.consent("dan", member) == 403
    assert _row(engine, member).manager_consent_at is None
