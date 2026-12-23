"""The operator's controls over their own agents, on the server (issue #35)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from swairm_server import daemon_link
from swairm_server.app import create_app
from swairm_server.auth import CSRF_HEADER, AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.db.models import (
    Approval,
    AuditEvent,
    Daemon,
    Delivery,
    Project,
    ProjectAgent,
    Task,
)
from swairm_server.direction import (
    daemon_commanded,
    daemon_connected,
    daemon_revoked,
    interim_candidates,
)
from swairm_server.task_lifecycle import OfferBook, assign_for_daemon, release_overdue
from swairm_shared.protocol import Hello, Report
from tests.server.db.test_bundles import LIMITS
from tests.server.db.test_daemons import PASSWORD
from tests.server.db.test_direction import Cast, _beat, _presence, cast
from tests.server.db.test_management import Manager, _add_agent
from tests.server.db.test_task_lifecycle import Team, _status, _task

pytestmark = pytest.mark.db
__all__ = ["cast"]


@pytest.fixture
def client(server_url: str, tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(
        server_url, AuthSettings(registration="open", **LIMITS), BundleStore(tmp_path / "b")
    )
    with TestClient(app, base_url="https://testserver") as client:
        yield client


def _put(client: TestClient, who: str, team: Team, what: str, body: dict[str, Any]) -> int:
    login = client.post("/api/auth/login", json={"email": who, "password": PASSWORD})
    headers = {CSRF_HEADER: login.json()["csrf_token"]}
    return client.put(
        f"/api/daemons/{team.daemon_id}/{what}", json=body, headers=headers
    ).status_code


def _hold(client: TestClient, team: Team, hold: str) -> int:
    return _put(client, "bob@example.org", team, "hold", {"hold": hold})


def _offers(engine: Engine, team: Team) -> list[uuid.UUID]:
    with Session(engine) as db, db.begin():
        return [offer.task_id for offer in assign_for_daemon(db, team.daemon_id, OfferBook())]


def test_a_pause_stops_the_offers_and_nothing_else(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    task_id = _task(engine, cast.bob, status="ready")
    assert _hold(client, cast.bob, "paused") == 200
    assert _presence(engine, cast.bob.worker_id) == "paused"
    assert _offers(engine, cast.bob) == []
    Manager(client, cast.bob, cast.interim).ok("get_team")
    assert _hold(client, cast.bob, "none") == 200
    assert _presence(engine, cast.bob.worker_id) == "online"
    assert _offers(engine, cast.bob) == [task_id]


@pytest.mark.parametrize("hold", ["withdrawn", "stopped"])
def test_a_withdrawal_and_a_stop_give_the_tasks_back_and_cut_the_tools(
    client: TestClient, engine: Engine, cast: Cast, hold: str
) -> None:
    task_id = _task(engine, cast.bob, status="in_progress", assignee_id=cast.bob.worker_id)
    with Session(engine) as db, db.begin():
        db.add(
            Approval(
                project_id=cast.bob.project_id,
                kind="plan",
                justification="j",
                payload={},
                requested_by_id=cast.interim,
                requested_by_name="interim",
            )
        )
    assert _hold(client, cast.bob, hold) == 200
    task = _status(engine, task_id)
    assert (task.status, task.attempt_count) == ("ready", 0)
    Manager(client, cast.bob, cast.interim).refused("get_team")
    assert _offers(engine, cast.bob) == []
    with Session(engine) as db:
        decision = db.scalars(select(Approval.decision)).one()
        event = db.scalars(select(AuditEvent).where(AuditEvent.action == "daemon.hold_set")).one()
    assert decision == ("cancelled" if hold == "stopped" else "pending")
    assert (event.actor_type, event.details) == ("operator", {"from": "none", "to": hold})


def test_neither_side_lifts_what_the_other_asked(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    def daemon(what: str, status: str) -> str:
        with Session(engine) as db, db.begin():
            if what == "hello":
                daemon_connected(db, cast.bob.daemon_id, status)
            else:
                daemon_commanded(db, cast.bob.daemon_id, status)
        return _presence(engine, cast.bob.worker_id)

    _hold(client, cast.bob, "stopped")
    assert daemon("hello", "online") == "stopped"
    assert daemon("command", "resumed") == "stopped"
    _beat(engine, cast.bob)
    assert _presence(engine, cast.bob.worker_id) == "stopped"
    assert daemon("command", "paused") == "stopped"
    _hold(client, cast.bob, "none")
    assert _presence(engine, cast.bob.worker_id) == "paused"
    assert daemon("command", "emergency_stop") == "stopped"
    _hold(client, cast.bob, "paused")
    _hold(client, cast.bob, "none")
    assert _presence(engine, cast.bob.worker_id) == "stopped"


def test_a_revocation_ends_everything_even_after_a_withdrawal(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    task_id = _task(engine, cast.bob, status="awaiting_approval", assignee_id=cast.bob.worker_id)
    with Session(engine) as db, db.begin():
        db.add(
            Approval(
                project_id=cast.bob.project_id,
                kind="sensitive_action",
                task_id=task_id,
                commit_sha="a" * 40,
                requested_by_id=cast.bob.manager_id,
                requested_by_name="manager-1",
            )
        )
    assert _hold(client, cast.bob, "withdrawn") == 200
    assert _status(engine, task_id).status == "awaiting_approval"
    login = client.post("/api/auth/login", json={"email": "bob@example.org", "password": PASSWORD})
    headers = {CSRF_HEADER: login.json()["csrf_token"]}
    for _ in range(2):
        answer = client.post(f"/api/daemons/{cast.bob.daemon_id}/revoke", headers=headers)
        assert answer.status_code == 204
    # At once: no other daemon had to call.
    assert _status(engine, task_id).status == "in_review"
    with Session(engine) as db:
        assert db.scalars(select(Approval.decision)).one() == "cancelled"
        assert db.scalars(select(Daemon.revoked_at)).all().count(None) == 1


@pytest.mark.parametrize("settled_by", ["revocation", "heartbeat"])
def test_a_revocation_cancels_the_merges_its_agents_accepted(
    client: TestClient, engine: Engine, cast: Cast, settled_by: str
) -> None:
    """Also when only another daemon's heartbeat is left to settle it."""
    task_id = _task(engine, cast.bob, status="merging", assignee_id=cast.bob.worker_id)
    with Session(engine) as db, db.begin():
        db.add(
            Delivery(
                task_id=task_id,
                project_id=cast.bob.project_id,
                commit_sha="a" * 40,
                final=True,
                status="merging",
                accepted_by_id=cast.interim,
                accepted_at=datetime.now(UTC),
            )
        )
    assert _hold(client, cast.bob, "withdrawn") == 200
    assert _status(engine, task_id).status == "merging"
    with Session(engine) as db, db.begin():
        db.get_one(Daemon, cast.bob.daemon_id).revoked_at = datetime.now(UTC)
    if settled_by == "revocation":
        with Session(engine) as db, db.begin():
            daemon_revoked(db, cast.bob.daemon_id)
    else:
        _beat(engine, cast.ada)
    assert _status(engine, task_id).status == "in_review"


def test_a_revoked_daemon_says_nothing_more(engine: Engine, cast: Cast) -> None:
    """Its last messages may still wait for the lock when its token is revoked."""
    with Session(engine) as db, db.begin():
        db.get_one(Daemon, cast.bob.daemon_id).revoked_at = datetime.now(UTC)
        daemon_revoked(db, cast.bob.daemon_id)
    factory, book = sessionmaker(engine), OfferBook()
    hello = Hello(protocol=1, daemon_version="0.1.0", status="online")
    daemon_link._record_hello(factory, cast.bob.daemon_id, hello, book)
    daemon_link._record_report(factory, cast.bob.daemon_id, Report(event="resumed"), book)
    _task(engine, cast.bob, status="ready")
    assert daemon_link._turn(factory, cast.bob.daemon_id, book) == []
    assert _presence(engine, cast.bob.worker_id) == "stopped"


def test_a_held_daemon_that_was_silent_comes_back_held(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    _beat(engine, cast.ada, silent=cast.bob)
    assert _presence(engine, cast.bob.worker_id) == "offline"
    _hold(client, cast.bob, "paused")
    assert _presence(engine, cast.bob.worker_id) == "offline"
    _beat(engine, cast.bob)
    assert _presence(engine, cast.bob.worker_id) == "paused"


def test_only_a_resume_makes_a_hold_lighter(client: TestClient, engine: Engine, cast: Cast) -> None:
    _hold(client, cast.bob, "stopped")
    assert _hold(client, cast.bob, "paused") == 409
    assert _hold(client, cast.bob, "withdrawn") == 409
    assert _hold(client, cast.bob, "stopped") == 200
    assert _hold(client, cast.bob, "anything") == 422
    assert _presence(engine, cast.bob.worker_id) == "stopped"


@pytest.mark.parametrize(
    ("what", "body"),
    [
        ("hold", {"hold": "stopped"}),
        ("limits", {"max_concurrent_tasks": 1, "max_task_minutes": 1}),
    ],
)
def test_operators_control_their_own_daemons_only(
    client: TestClient, engine: Engine, cast: Cast, what: str, body: dict[str, Any]
) -> None:
    # Ada leads the project; Bob's agents are still not hers.
    assert _put(client, "ada@example.org", cast.bob, what, body) == 404
    url = f"/api/daemons/{cast.bob.daemon_id}/{what}"
    client.post("/api/auth/login", json={"email": "bob@example.org", "password": PASSWORD})
    assert client.put(url, json=body).status_code == 403
    client.cookies.clear()
    assert client.put(url, json=body).status_code in (401, 403)
    with Session(engine) as db, db.begin():
        db.execute(update(Daemon).values(revoked_at=datetime.now(UTC)))
    assert _put(client, "bob@example.org", cast.bob, what, body) == 409
    with Session(engine) as db:
        assert set(db.scalars(select(Daemon.hold))) == {"none"}


def test_the_operators_limits_apply_on_the_server(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    def limit(tasks: int | None, minutes: int | None) -> int:
        body = {"max_concurrent_tasks": tasks, "max_task_minutes": minutes}
        return _put(client, "bob@example.org", cast.bob, "limits", body)

    first = _task(engine, cast.bob, status="in_progress", assignee_id=cast.interim)
    second = _task(engine, cast.bob, status="ready")
    assert limit(1, 30) == 200
    assert _offers(engine, cast.bob) == []
    assert limit(2, 30) == 200
    assert _offers(engine, cast.bob) == [second]
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        assert release_overdue(db, now + timedelta(minutes=29)) == 0
        assert release_overdue(db, now + timedelta(minutes=32)) == 1
        assert db.get_one(Task, first).status == "ready"
    for tasks, minutes in ((0, None), (33, None), (None, 0), (None, 1441)):
        assert limit(tasks, minutes) == 422
    assert limit(None, None) == 200


def test_the_limit_leaves_its_place_to_a_worker_that_has_a_task(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    """The oldest worker has nothing to do in its team: the next one is served."""
    other = _add_agent(engine, cast.bob, "other-manager", "manager", None)
    late = _add_agent(engine, cast.bob, "late", "worker", other)
    body = {"max_concurrent_tasks": 1, "max_task_minutes": None}
    assert _put(client, "bob@example.org", cast.bob, "limits", body) == 200
    ready = [_task(engine, cast.bob, status="ready", manager=other) for _ in range(2)]
    assert _offers(engine, cast.bob) == ready[:1]
    assert _status(engine, ready[0]).assignee_id == late
    assert _offers(engine, cast.bob) == []


@pytest.mark.parametrize("hold", ["paused", "withdrawn", "stopped"])
def test_an_agent_added_to_a_held_daemon_is_held_at_once(
    client: TestClient, engine: Engine, cast: Cast, hold: str
) -> None:
    assert _hold(client, cast.bob, hold) == 200
    manager = _add_agent(engine, cast.bob, "new-manager", "manager", None)
    _add_agent(engine, cast.bob, "new-worker", "worker", manager)
    _task(engine, cast.bob, status="ready", manager=manager)
    assert _presence(engine, manager) == "offline"
    assert _offers(engine, cast.bob) == []
    call = Manager(client, cast.bob, manager)
    if hold == "paused":
        call.ok("get_team")
    else:
        call.refused("get_team")


def test_an_eligible_agent_is_named_while_there_is_no_interim(engine: Engine, cast: Cast) -> None:
    with Session(engine) as db, db.begin():
        project = db.get_one(Project, cast.ada.project_id)
        assert interim_candidates(db, project) == []
        project.interim_id = None
        assert interim_candidates(db, project) == ["interim"]
        db.get_one(ProjectAgent, cast.interim).manager_consent_at = None
        assert interim_candidates(db, project) == []
