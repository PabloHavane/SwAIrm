"""Projects, members and role rights, against the development database."""

import hashlib
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from swairm_server.app import create_app
from swairm_server.audit import lock_chain
from swairm_server.auth import CSRF_HEADER, SESSION_COOKIE, AuthSettings
from swairm_server.db.models import Agent, AuditEvent, Daemon, Membership, ProjectAgent

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple"  # noqa: S105 (test accounts only)
PROJECT = {"name": "Alpha", "objective": "Ship it", "workspace_ref": "https://example.org/r"}


@dataclass
class User:
    email: str
    id: str
    token: str
    csrf: str


class Api:
    """One client, several signed-in operators: each call uses one operator's session."""

    def __init__(self, client: TestClient) -> None:
        self.client = client

    def user(self, name: str) -> User:
        email = f"{name}@example.org"
        body = {"email": email, "password": PASSWORD, "display_name": name}
        assert self.client.post("/api/auth/register", json=body).status_code == 202
        self.client.cookies.clear()
        response = self.client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        assert response.status_code == 200
        info = response.json()
        return User(
            email, info["operator_id"], self.client.cookies[SESSION_COOKIE], info["csrf_token"]
        )

    def call(self, user: User, method: str, url: str, json: Any = None) -> Response:
        self.client.cookies.clear()
        self.client.cookies.set(SESSION_COOKIE, user.token)
        return self.client.request(method, url, json=json, headers={CSRF_HEADER: user.csrf})


@pytest.fixture
def api(server_url: str) -> Iterator[Api]:
    settings = AuthSettings(
        registration="open", requests_per_minute=10_000, auth_attempts_per_minute=1_000
    )
    with TestClient(create_app(server_url, settings), base_url="https://testserver") as client:
        yield Api(client)


def _project(api: Api, lead: User) -> str:
    response = api.call(lead, "POST", "/api/projects", PROJECT)
    assert response.status_code == 201
    return str(response.json()["id"])


def _add(api: Api, by: User, project: str, member: User, role: str) -> Response:
    return api.call(
        by, "POST", f"/api/projects/{project}/members", {"email": member.email, "role": role}
    )


def _actions(engine: Engine) -> list[str]:
    with Session(engine) as db:
        return list(db.scalars(select(AuditEvent.action).order_by(AuditEvent.id)))


def _attach_agent(
    engine: Engine, project: str, operator: str, role: str = "worker", consent: bool = True
) -> str:
    """Attach an agent of ``operator`` to the project, directly in the database."""
    with Session(engine) as db, db.begin():
        operator_id = uuid.UUID(operator)
        daemon = Daemon(
            operator_id=operator_id,
            operator_name="x",
            name="d",
            token_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
        )
        db.add(daemon)
        db.flush()
        agent = Agent(
            operator_id=operator_id, operator_name="x", daemon_id=daemon.id, name="a", runtime="r"
        )
        db.add(agent)
        db.flush()
        member = ProjectAgent(
            project_id=uuid.UUID(project),
            agent_id=agent.id,
            agent_name="a",
            agent_role=role,
            manager_consent_at=datetime.now(UTC) if consent else None,
        )
        db.add(member)
        db.flush()
        return str(member.id)


def test_the_creator_becomes_lead_owner(api: Api, engine: Engine) -> None:
    ada = api.user("ada")

    response = api.call(ada, "POST", "/api/projects", PROJECT)

    assert response.status_code == 201
    project = response.json()
    assert project["lead_owner_id"] == ada.id
    assert project["role"] == "owner"
    assert project["interim_id"] is None
    members = api.call(ada, "GET", f"/api/projects/{project['id']}/members").json()
    assert members == [
        {"operator_id": ada.id, "operator_name": "ada", "role": "owner", "lead_owner": True}
    ]
    assert _actions(engine)[-1] == "project.created"


@pytest.mark.parametrize(
    "body",
    [
        PROJECT | {"name": ""},
        PROJECT | {"objective": " "},
        PROJECT | {"workspace_ref": "a\x00b"},
        PROJECT | {"workspace_type": "svn"},
        PROJECT | {"lead_owner_id": str(uuid.uuid4())},
        PROJECT | {"name": "x" * 201},
    ],
)
def test_invalid_projects_are_refused(api: Api, body: dict[str, str]) -> None:
    ada = api.user("ada")

    assert api.call(ada, "POST", "/api/projects", body).status_code == 422


def test_non_members_see_nothing(api: Api) -> None:
    ada, eve = api.user("ada"), api.user("eve")
    project = _project(api, ada)

    assert api.call(eve, "GET", "/api/projects").json() == []
    for method, url in [
        ("GET", f"/api/projects/{project}"),
        ("GET", f"/api/projects/{project}/members"),
        ("POST", f"/api/projects/{project}/members"),
        ("PUT", f"/api/projects/{project}/interim"),
        ("GET", f"/api/projects/{uuid.uuid4()}"),
    ]:
        body: dict[str, Any] | None = None
        if url.endswith("members"):
            body = {"email": eve.email, "role": "owner"}
        elif url.endswith("interim"):
            body = {"project_agent_id": None}
        assert api.call(eve, method, url, body).status_code == 404, url


# role -> what that role may do: read, invite a developer, invite an owner,
# change a role, remove a member, designate the interim.
MATRIX = {
    "owner": (True, True, True, True, True, False),
    "maintainer": (True, True, False, False, False, False),
    "developer": (True, False, False, False, False, False),
    "observer": (True, False, False, False, False, False),
}


@pytest.mark.parametrize("role", sorted(MATRIX))
def test_role_rights_matrix(api: Api, role: str) -> None:
    ada, bob, carl, dina = (api.user(name) for name in ("ada", "bob", "carl", "dina"))
    project = _project(api, ada)
    assert _add(api, ada, project, bob, role).status_code == 201
    assert _add(api, ada, project, dina, "observer").status_code == 201
    read, invite, invite_owner, change, remove, interim = MATRIX[role]

    def ok(response: Response, expected: bool, success: int) -> None:
        assert response.status_code == (success if expected else 403), response.text

    ok(api.call(bob, "GET", f"/api/projects/{project}"), read, 200)
    ok(api.call(bob, "GET", f"/api/projects/{project}/members"), read, 200)
    ok(_add(api, bob, project, carl, "developer"), invite, 201)
    eve = api.user("eve")
    ok(_add(api, bob, project, eve, "owner"), invite_owner, 201)
    url = f"/api/projects/{project}/members/{dina.id}"
    ok(api.call(bob, "PATCH", url, {"role": "developer"}), change, 200)
    ok(api.call(bob, "DELETE", url), remove, 204)
    interim_url = f"/api/projects/{project}/interim"
    ok(api.call(bob, "PUT", interim_url, {"project_agent_id": None}), interim, 200)


def test_only_the_lead_owner_designates_the_interim(api: Api, engine: Engine) -> None:
    ada, bob, carl, dina = (api.user(name) for name in ("ada", "bob", "carl", "dina"))
    project = _project(api, ada)
    _add(api, ada, project, bob, "maintainer")
    _add(api, ada, project, carl, "developer")
    _add(api, ada, project, dina, "owner")
    url = f"/api/projects/{project}/interim"
    maintainer_agent = _attach_agent(engine, project, bob.id)
    developer_agent = _attach_agent(engine, project, carl.id)
    director = _attach_agent(engine, project, ada.id, role="director")
    other_project = _project(api, ada)
    elsewhere = _attach_agent(engine, other_project, ada.id)

    assert api.call(dina, "PUT", url, {"project_agent_id": maintainer_agent}).status_code == 403
    assert api.call(ada, "PUT", url, {"project_agent_id": developer_agent}).status_code == 409
    assert api.call(ada, "PUT", url, {"project_agent_id": director}).status_code == 409
    assert api.call(ada, "PUT", url, {"project_agent_id": elsewhere}).status_code == 404
    unwilling = _attach_agent(engine, project, bob.id, consent=False)
    assert api.call(ada, "PUT", url, {"project_agent_id": unwilling}).status_code == 409
    response = api.call(ada, "PUT", url, {"project_agent_id": maintainer_agent})
    assert response.status_code == 200
    assert response.json()["interim_id"] == maintainer_agent
    demote = f"/api/projects/{project}/members/{bob.id}"
    assert api.call(ada, "PATCH", demote, {"role": "developer"}).status_code == 409
    assert api.call(ada, "PATCH", demote, {"role": "owner"}).status_code == 200
    cleared = api.call(ada, "PUT", url, {"project_agent_id": None})
    assert cleared.json()["interim_id"] is None
    assert _actions(engine)[-3:] == [
        "project.interim_set",
        "member.role_changed",
        "project.interim_set",
    ]
    assert api.call(ada, "PATCH", demote, {"role": "developer"}).status_code == 200


def test_the_lead_owner_stays_an_owner_and_a_member(api: Api) -> None:
    ada, dina = api.user("ada"), api.user("dina")
    project = _project(api, ada)
    _add(api, ada, project, dina, "owner")
    url = f"/api/projects/{project}/members/{ada.id}"

    assert api.call(dina, "PATCH", url, {"role": "maintainer"}).status_code == 409
    assert api.call(ada, "PATCH", url, {"role": "observer"}).status_code == 409
    assert api.call(dina, "DELETE", url).status_code == 409
    assert api.call(ada, "PATCH", url, {"role": "owner"}).status_code == 200


def test_invitations_need_an_existing_operator_once(api: Api) -> None:
    ada, bob = api.user("ada"), api.user("bob")
    project = _project(api, ada)
    url = f"/api/projects/{project}/members"

    assert (
        api.call(ada, "POST", url, {"email": "nobody@example.org", "role": "developer"}).status_code
        == 404
    )
    assert api.call(ada, "POST", url, {"email": bob.email, "role": "developer"}).status_code == 201
    assert (
        api.call(ada, "POST", url, {"email": "BOB@example.org", "role": "observer"}).status_code
        == 409
    )
    assert api.call(ada, "POST", url, {"email": bob.email, "role": "admin"}).status_code == 422


def test_a_member_with_an_agent_in_the_project_is_not_removed(api: Api, engine: Engine) -> None:
    ada, bob = api.user("ada"), api.user("bob")
    project = _project(api, ada)
    _add(api, ada, project, bob, "developer")
    _attach_agent(engine, project, bob.id)

    response = api.call(ada, "DELETE", f"/api/projects/{project}/members/{bob.id}")

    assert response.status_code == 409
    with Session(engine) as db:
        assert db.scalar(select(Membership.role).where(Membership.operator_id == uuid.UUID(bob.id)))


def test_every_change_is_audited(api: Api, engine: Engine) -> None:
    ada, bob = api.user("ada"), api.user("bob")
    project = _project(api, ada)
    _add(api, ada, project, bob, "developer")
    url = f"/api/projects/{project}/members/{bob.id}"
    api.call(ada, "PATCH", url, {"role": "maintainer"})
    api.call(ada, "PATCH", url, {"role": "maintainer"})  # no change, no event
    api.call(ada, "DELETE", url)

    with Session(engine) as db:
        events = db.scalars(
            select(AuditEvent)
            .where(AuditEvent.project_id == uuid.UUID(project))
            .order_by(AuditEvent.id)
        ).all()
    assert [event.action for event in events] == [
        "project.created",
        "member.added",
        "member.role_changed",
        "member.removed",
    ]
    assert all(event.actor_id == uuid.UUID(ada.id) for event in events)
    assert events[2].details == {"previous": "developer", "role": "maintainer"}


def test_state_changes_need_the_csrf_token(api: Api) -> None:
    ada = api.user("ada")
    api.client.cookies.clear()
    api.client.cookies.set(SESSION_COOKIE, ada.token)

    assert api.client.post("/api/projects", json=PROJECT).status_code == 403


@pytest.mark.parametrize("request_kind", ["restore", "remove", "invite", "invite_owner", "interim"])
def test_a_right_lost_while_waiting_for_the_lock_is_refused(
    api: Api, engine: Engine, request_kind: str
) -> None:
    """An owner being demoted cannot restore themself, nor use their old role."""
    ada, bob, cid, dee = (api.user(name) for name in ("ada", "bob", "cid", "dee"))
    project = _project(api, ada)
    for user, role in ((bob, "owner"), (cid, "developer")):
        assert _add(api, ada, project, user, role).status_code == 201
    # The interim is the lead owner's to set: here only its lock and check are exercised.
    caller = ada if request_kind == "interim" else bob
    after = "maintainer" if request_kind == "invite_owner" else "developer"
    base = f"/api/projects/{project}"
    method, url, body = {
        "restore": ("PATCH", f"{base}/members/{bob.id}", {"role": "owner"}),
        "remove": ("DELETE", f"{base}/members/{cid.id}", None),
        "invite": ("POST", f"{base}/members", {"email": dee.email, "role": "observer"}),
        "invite_owner": ("POST", f"{base}/members", {"email": dee.email, "role": "owner"}),
        "interim": ("PUT", f"{base}/interim", {"project_agent_id": None}),
    }[request_kind]
    codes: list[int] = []
    with Session(engine) as db, db.begin():
        lock_chain(db)
        waiting = threading.Thread(
            target=lambda: codes.append(api.call(caller, method, url, body).status_code)
        )
        waiting.start()
        waiting.join(1)
        assert waiting.is_alive()
        db.execute(
            update(Membership)
            .where(Membership.operator_id == uuid.UUID(caller.id))
            .values(role=after)
        )
    waiting.join(10)
    assert codes == [403]
    with Session(engine) as db:
        roles = dict(db.execute(select(Membership.operator_name, Membership.role)).tuples().all())
    assert roles[caller.email.split("@")[0]] == after
    assert "cid" in roles
    assert "dee" not in roles
