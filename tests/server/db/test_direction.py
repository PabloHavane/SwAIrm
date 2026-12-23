"""Presence, the interim director, withdrawal and wakes (issue #31)."""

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

from swairm_server import wakes
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.daemon_link import PATH
from swairm_server.db.models import (
    Agent,
    Approval,
    AuditEvent,
    Daemon,
    Membership,
    Project,
    ProjectAgent,
    Task,
    WakeRequest,
)
from swairm_server.direction import OFFLINE_AFTER, daemon_commanded, daemon_connected, heartbeat
from swairm_server.events import due_wakes
from swairm_server.task_lifecycle import SYSTEM, OfferBook, assign_for_daemon, report_failure
from swairm_server.wakes import notify, take_wake
from swairm_shared import protocol
from tests.server.db.test_agents import make_world
from tests.server.db.test_bundles import LIMITS, _daemon
from tests.server.db.test_management import Manager, _add_agent
from tests.server.db.test_task_lifecycle import Team, _agent, _status, _task, _team

pytestmark = pytest.mark.db


@pytest.fixture
def client(server_url: str, tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(
        server_url, AuthSettings(registration="open", **LIMITS), BundleStore(tmp_path / "b")
    )
    with TestClient(app, base_url="https://testserver") as client:
        yield client


@dataclass
class Cast:
    """Ada, the lead owner, runs the director; Bob, a maintainer, the interim and a team."""

    ada: Team
    bob: Team
    director: uuid.UUID
    interim: uuid.UUID


@pytest.fixture
def cast(client: TestClient, engine: Engine) -> Cast:
    ada = _team(engine, _daemon(client, "ada@example.org"))
    bobs = _daemon(client, "bob@example.org")
    director = _add_agent(engine, ada, "director", "director", None)
    with Session(engine) as db, db.begin():
        daemon = db.get_one(Daemon, uuid.UUID(bobs["id"]))
        project = db.get_one(Project, ada.project_id)
        db.add(
            Membership(
                project_id=project.id,
                operator_id=daemon.operator_id,
                operator_name=daemon.operator_name,
                role="maintainer",
            )
        )
        db.flush()
        interim = _agent(db, daemon, project, "interim", "manager", director)
        worker = _agent(db, daemon, project, "worker-2", "worker", interim)
        db.get_one(ProjectAgent, interim).manager_consent_at = datetime.now(UTC)
        db.get_one(ProjectAgent, ada.manager_id).reports_to_id = director
        project.interim_id = interim
    bob = Team(uuid.UUID(bobs["id"]), bobs["token"], ada.project_id, interim, worker)
    for team in (ada, bob):
        _beat(engine, team)
    return Cast(ada, bob, director, interim)


def _beat(engine: Engine, team: Team, silent: Team | None = None) -> None:
    """A heartbeat of ``team``'s daemon, with ``silent``'s unheard of for long."""
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        db.execute(update(Daemon).where(Daemon.id == team.daemon_id).values(last_seen_at=now))
        if silent is not None:
            long_ago = now - OFFLINE_AFTER - timedelta(seconds=1)
            db.execute(
                update(Daemon).where(Daemon.id == silent.daemon_id).values(last_seen_at=long_ago)
            )
        heartbeat(db, team.daemon_id, now)


def _project(engine: Engine, cast: Cast) -> tuple[str, str]:
    with Session(engine) as db:
        project = db.get_one(Project, cast.ada.project_id)
        return project.direction, project.status


def _presence(engine: Engine, member: uuid.UUID) -> str:
    with Session(engine) as db:
        return db.scalars(
            select(Agent.status)
            .join(ProjectAgent, ProjectAgent.agent_id == Agent.id)
            .where(ProjectAgent.id == member)
        ).one()


def _reasons(engine: Engine, member: uuid.UUID) -> list[str]:
    with Session(engine) as db:
        rows = db.scalars(
            select(WakeRequest).where(WakeRequest.to_agent_id == member).order_by(WakeRequest.id)
        )
        return [row.reason for row in rows]


def _command(engine: Engine, team: Team, event: str) -> None:
    with Session(engine) as db, db.begin():
        daemon_commanded(db, team.daemon_id, event)


def _set(engine: Engine, member: uuid.UUID, **values: Any) -> None:
    with Session(engine) as db, db.begin():
        db.execute(update(ProjectAgent).where(ProjectAgent.id == member).values(**values))


# --- Presence and withdrawal ---------------------------------------------------------


def test_presence_follows_the_daemon(engine: Engine, cast: Cast) -> None:
    assert _presence(engine, cast.interim) == "online"
    _command(engine, cast.bob, "paused")
    assert _presence(engine, cast.interim) == "paused"
    # A heartbeat does not undo the operator's own command.
    _beat(engine, cast.bob)
    assert _presence(engine, cast.interim) == "paused"
    _command(engine, cast.bob, "resumed")
    _beat(engine, cast.ada, silent=cast.bob)
    assert _presence(engine, cast.interim) == "offline"
    assert any("now offline" in reason for reason in _reasons(engine, cast.director))
    _beat(engine, cast.bob)
    assert _presence(engine, cast.interim) == "online"


@pytest.mark.parametrize("event", ["withdrawn", "emergency_stop"])
def test_a_withdrawn_agents_task_goes_back_to_the_pool(
    engine: Engine, cast: Cast, event: str
) -> None:
    worker = cast.bob.worker_id
    held = _task(
        engine,
        cast.bob,
        status="in_progress",
        assignee_id=worker,
        assignee_name="worker-2",
        reserved_for_id=worker,
    )
    other = _task(engine, cast.ada, status="in_progress", assignee_id=cast.ada.worker_id)
    reviewed = _task(engine, cast.bob, status="in_review", assignee_id=worker)
    _command(engine, cast.bob, event)
    task = _status(engine, held)
    # Not a failure of the task, and any worker of the team may take it.
    assert (task.status, task.assignee_id, task.reserved_for_id) == ("ready", None, None)
    assert (task.attempt_count, task.failure_count) == (0, 0)
    assert _status(engine, other).status == "in_progress"
    assert _status(engine, reviewed).status == "in_review"
    assert _presence(engine, worker) == "stopped"
    with Session(engine) as db:
        details = db.scalars(
            select(AuditEvent.details).where(AuditEvent.target == f"task:{held}")
        ).all()
    assert [(d or {}).get("reason") for d in details] == [event]


def test_a_stopped_or_paused_worker_is_offered_nothing(engine: Engine, cast: Cast) -> None:
    _task(engine, cast.bob)
    for event in ("withdrawn", "paused"):
        _command(engine, cast.bob, event)
        with Session(engine) as db, db.begin():
            assert assign_for_daemon(db, cast.bob.daemon_id, OfferBook()) == []
    with Session(engine) as db, db.begin():
        daemon_connected(db, cast.bob.daemon_id, "online")
        assert len(assign_for_daemon(db, cast.bob.daemon_id, OfferBook())) == 1


def test_a_revoked_daemons_tasks_are_taken_back(engine: Engine, cast: Cast) -> None:
    held = _task(engine, cast.bob, status="in_progress", assignee_id=cast.bob.worker_id)
    with Session(engine) as db, db.begin():
        db.execute(
            update(Daemon)
            .where(Daemon.id == cast.bob.daemon_id)
            .values(revoked_at=datetime.now(UTC))
        )
    _beat(engine, cast.ada)
    assert _status(engine, held).status == "ready"
    assert _presence(engine, cast.interim) == "stopped"


def test_a_daemon_that_connects_stopped_or_is_revoked_later_keeps_no_task(
    engine: Engine, cast: Cast
) -> None:
    held: dict[str, Any] = {"status": "in_progress", "assignee_id": cast.bob.worker_id}
    first = _task(engine, cast.bob, **held)
    with Session(engine) as db, db.begin():
        daemon_connected(db, cast.bob.daemon_id, "stopped")
    assert _status(engine, first).status == "ready"
    # Stopped already when its token is revoked.
    second = _task(engine, cast.bob, **held)
    with Session(engine) as db, db.begin():
        db.get_one(Daemon, cast.bob.daemon_id).revoked_at = datetime.now(UTC)
    _beat(engine, cast.ada)
    assert _status(engine, second).status == "ready"


@pytest.mark.parametrize("event", ["emergency_stop", "revoked", "withdrawn"])
def test_an_emergency_stop_or_a_revocation_cancels_what_the_agent_asked_of_humans(
    client: TestClient, engine: Engine, cast: Cast, event: str
) -> None:
    task_id = _task(
        engine,
        cast.ada,
        status="in_review",
        manager=cast.director,
        assignee_id=cast.bob.worker_id,
        deliverable_ref="a" * 40,
    )
    director = Manager(client, cast.ada, cast.director)
    director.ok("review_deliverable", task_id=str(task_id), decision="accept")
    director.ok("request_approval", kind="merge_main", justification="j", commit_sha="b" * 40)
    if event == "revoked":
        with Session(engine) as db, db.begin():
            db.get_one(Daemon, cast.ada.daemon_id).revoked_at = datetime.now(UTC)
        _beat(engine, cast.bob)
    else:
        _command(engine, cast.ada, event)
    stopped = event != "withdrawn"
    woken = f"Task {task_id} waits for a review again." in _reasons(engine, cast.director)
    assert woken == stopped
    with Session(engine) as db:
        rows = db.scalars(select(Approval)).all()
        assert [row.decision for row in rows] == ["cancelled" if stopped else "pending"] * 2
        assert all(row.decided_by_operator_id is None for row in rows)
    assert _status(engine, task_id).status == ("in_review" if stopped else "awaiting_approval")


# --- Interim -------------------------------------------------------------------------


def test_the_interim_directs_while_the_director_is_away(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    review = _task(
        engine,
        cast.ada,
        status="in_review",
        manager=cast.director,
        assignee_id=cast.ada.worker_id,
    )
    own = _task(engine, cast.bob, status="failed", failure_count=3)
    interim = Manager(client, cast.bob, cast.interim)
    decision = {"task_id": str(review), "decision": "return", "comment": "Add a test"}
    interim.refused("write_logbook", content="x")
    assert "No such task" in interim.refused("review_deliverable", **decision)

    _beat(engine, cast.bob, silent=cast.ada)
    assert _project(engine, cast) == ("interim", "active")
    assert any("you direct" in reason for reason in _reasons(engine, cast.interim))
    interim.ok("write_logbook", content="I take over")
    interim.ok("review_deliverable", **decision)
    # Its own team stays its own.
    interim.ok("resolve_failure", task_id=str(own), decision="retry")
    team = interim.ok("get_team")
    assert {r["agent_name"] for r in team["reports"]} == {"manager-1", "interim", "worker-2"}
    # Neither the chart nor the director's place changed.
    with Session(engine) as db:
        roles = {
            m.agent_name: (m.agent_role, m.reports_to_id) for m in db.scalars(select(ProjectAgent))
        }
    assert roles["director"] == ("director", None)
    assert roles["interim"] == ("manager", cast.director)

    _beat(engine, cast.ada)
    assert _project(engine, cast) == ("director", "active")
    interim.refused("write_logbook", content="x")
    assert "No such task" in interim.refused("get_task", task_id=str(review))


def test_the_acting_interim_assigns_within_each_team(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    top = _task(engine, cast.ada, manager=cast.director)
    own = _task(engine, cast.bob)
    _beat(engine, cast.bob, silent=cast.ada)
    interim = Manager(client, cast.bob, cast.interim)
    interim.ok("assign_task", task_id=str(top), assign_to=None)
    assert _status(engine, top).manager_id == cast.director
    manager, worker = str(cast.ada.manager_id), str(cast.bob.worker_id)
    assert "direct reports" in interim.refused("assign_task", task_id=str(own), assign_to=manager)
    assert "direct reports" in interim.refused("assign_task", task_id=str(top), assign_to=worker)
    interim.ok("assign_task", task_id=str(top), assign_to=manager)
    assert _status(engine, top).manager_id == cast.ada.manager_id


@pytest.mark.parametrize("missing", ["interim", "consent", "right"])
def test_without_an_interim_workers_finish_then_the_project_is_on_standby(
    engine: Engine, cast: Cast, missing: str
) -> None:
    if missing == "consent":
        _set(engine, cast.interim, manager_consent_at=None)
    with Session(engine) as db, db.begin():
        if missing == "interim":
            db.execute(update(Project).values(interim_id=None))
        if missing == "right":
            db.execute(
                update(Membership).where(Membership.role == "maintainer").values(role="developer")
            )
    held = _task(engine, cast.bob, status="in_progress", assignee_id=cast.bob.worker_id)
    waiting = _task(engine, cast.bob)
    _beat(engine, cast.bob, silent=cast.ada)
    assert _project(engine, cast) == ("none", "active")
    with Session(engine) as db, db.begin():
        db.get_one(Task, held).status = "in_review"
    with Session(engine) as db, db.begin():
        assert assign_for_daemon(db, cast.bob.daemon_id, OfferBook()) == []
    _beat(engine, cast.bob)
    assert _project(engine, cast) == ("none", "standby")

    _beat(engine, cast.ada)
    assert _project(engine, cast) == ("director", "active")
    assert _status(engine, waiting).status == "ready"


def test_a_withdrawn_director_leaves_its_seat_at_once(engine: Engine, cast: Cast) -> None:
    _command(engine, cast.ada, "withdrawn")
    _beat(engine, cast.bob)
    assert _project(engine, cast)[0] == "interim"


def test_losing_consent_or_the_designation_ends_the_interim_at_once(
    server_url: str, engine: Engine
) -> None:
    with make_world(server_url) as world:
        director, interim = world.director(), world.attach("mia", "mia-1")
        assert world.consent("mia", interim) == 200
        url = f"/api/projects/{world.project}/interim"

        def designate(member: str | None) -> int:
            body = {"project_agent_id": member}
            return world.api.call(world.users["ada"], "PUT", url, body).status_code

        def changes() -> list[tuple[str, dict[str, Any] | None]]:
            with Session(engine) as db:
                rows = db.execute(
                    select(AuditEvent.actor_type, AuditEvent.details)
                    .where(AuditEvent.action == "project.direction_changed")
                    .order_by(AuditEvent.id)
                )
                return [(actor, details) for actor, details in rows]

        def direction() -> str:
            with Session(engine) as db:
                return db.scalars(select(Project.direction)).one()

        assert designate(interim) == 200
        with Session(engine) as db, db.begin():
            for member, status in ((director, "stopped"), (interim, "online")):
                agent_id = db.get_one(ProjectAgent, uuid.UUID(member)).agent_id
                db.get_one(Agent, agent_id).status = status
            db.execute(update(Project).values(direction="interim"))
        # No heartbeat comes in between.
        assert world.consent("mia", interim, given=False) == 200
        assert direction() == "none"
        assert changes() == [("system", {"from": "interim", "to": "none"})]
        assert world.consent("mia", interim) == 200
        assert direction() == "interim"
        assert designate(None) == 200
        assert direction() == "none"
        assert changes()[-1] == ("operator", {"from": "interim", "to": "none"})
        assert len(changes()) == 3


def test_a_project_without_a_director_yet_is_left_alone(client: TestClient, engine: Engine) -> None:
    team = _team(engine, _daemon(client, "ada@example.org"))
    _beat(engine, team)
    with Session(engine) as db:
        project = db.get_one(Project, team.project_id)
        assert (project.direction, project.status) == ("director", "active")


# --- Wakes ---------------------------------------------------------------------------


def test_a_wake_is_signalled_until_its_events_are_taken(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    with Session(engine) as db, db.begin():
        db.query(WakeRequest).delete()
        notify(db, cast.director, "Task x waits for your review.")
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        assert due_wakes(db, cast.ada.daemon_id, now) == []  # still grouping
    with Session(engine) as db, db.begin():
        db.execute(update(WakeRequest).values(requested_at=now - timedelta(minutes=3)))
        for _ in range(2):
            assert [w.project_agent_id for w in due_wakes(db, cast.ada.daemon_id)] == [
                cast.director
            ]
        assert due_wakes(db, cast.bob.daemon_id) == []
    director = Manager(client, cast.ada, cast.director)
    answer = director.ok("take_events")
    assert [e["event"] for e in answer["events"]] == ["Task x waits for your review."]
    assert answer["acting_as_director"] is False
    assert answer["project_state"]["project"]["status"] == "active"
    assert director.ok("take_events")["events"] == []
    with Session(engine) as db, db.begin():
        assert due_wakes(db, cast.ada.daemon_id) == []


def test_the_acting_interim_gets_the_directors_events(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    _beat(engine, cast.bob, silent=cast.ada)
    with Session(engine) as db, db.begin():
        db.query(WakeRequest).delete()
        notify(db, cast.director, "For the director")
        db.flush()
        db.execute(update(WakeRequest).values(requested_at=datetime.now(UTC) - timedelta(hours=1)))
        assert [w.project_agent_id for w in due_wakes(db, cast.bob.daemon_id)] == [cast.interim]
    answer = Manager(client, cast.bob, cast.interim).ok("take_events")
    assert ([e["event"] for e in answer["events"]], answer["acting_as_director"]) == (
        ["For the director"],
        True,
    )


def test_a_quiet_manager_with_open_work_is_woken_from_time_to_time(
    engine: Engine, cast: Cast
) -> None:
    with Session(engine) as db, db.begin():
        db.query(WakeRequest).delete()
    late = datetime.now(UTC) + timedelta(minutes=31)
    with Session(engine) as db, db.begin():
        due_wakes(db, cast.ada.daemon_id, late)
    # No open work: no reason to spend tokens.
    assert _reasons(engine, cast.ada.manager_id) == []
    _task(engine, cast.ada)
    for at in (datetime.now(UTC), late, late):
        with Session(engine) as db, db.begin():
            due_wakes(db, cast.ada.daemon_id, at)
    assert _reasons(engine, cast.ada.manager_id) == [
        "Periodic check: look for stuck tasks and silent agents."
    ]


def test_submitted_work_wakes_its_manager_and_a_worker_gets_no_events(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    from swairm_server.task_lifecycle import SYSTEM, submitted

    task_id = _task(engine, cast.ada, status="in_progress", assignee_id=cast.ada.worker_id)
    with Session(engine) as db, db.begin():
        submitted(db, db.get_one(Task, task_id), SYSTEM)
    assert f"Task {task_id} waits for your review." in _reasons(engine, cast.ada.manager_id)
    worker = Manager(client, cast.ada, cast.ada.worker_id)
    assert worker.raw("take_events").status_code == 404


def test_an_interim_does_not_settle_its_own_failures_from_the_directors_place(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    team = cast.bob
    climbing = _task(engine, team, status="in_progress", assignee_id=team.worker_id)
    escalated = _task(
        engine,
        team,
        status="failed",
        manager=cast.director,
        escalation="superior",
        escalated_from_id=cast.interim,
        failure_count=6,
    )
    own = _task(engine, team, status="failed", manager=cast.director, assignee_id=cast.interim)
    _beat(engine, cast.bob, silent=cast.ada)
    assert _project(engine, cast)[0] == "interim"
    # It would climb to the place the same agent leads: it goes to the humans.
    with Session(engine) as db, db.begin():
        task = db.get_one(Task, climbing)
        task.failure_count = 5
        report_failure(db, task, SYSTEM)
    task = _status(engine, climbing)
    assert (task.status, task.escalation, task.manager_id) == ("failed", "human", cast.interim)
    interim = Manager(client, team, cast.interim)
    part = {"title": "t", "description": "d"}
    for task_id in (str(escalated), str(own)):
        for tool, arguments in (
            ("resolve_failure", {"task_id": task_id, "decision": "retry"}),
            (
                "resolve_failure",
                {"task_id": task_id, "decision": "split", "subtasks": [part, part]},
            ),
            ("create_subtask", {"parent_task_id": task_id, **part}),
        ):
            assert "another agent settles it" in interim.refused(tool, **arguments)
    interim.ok("resolve_failure", task_id=str(escalated), decision="escalate", comment="c")
    assert _status(engine, escalated).escalation == "human"


def test_a_daemon_that_comes_and_goes_wakes_its_superior_within_the_quota(
    engine: Engine, cast: Cast
) -> None:
    start = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        # What happened when the project was set up.
        take_wake(db, (cast.director,), start + timedelta(minutes=2))
        db.execute(update(WakeRequest).values(delivered_at=start - timedelta(hours=2)))
    woken = 0
    for n in range(20):
        _command(engine, cast.bob, "withdrawn")
        _command(engine, cast.bob, "resumed")
        with Session(engine) as db, db.begin():
            db.execute(
                update(WakeRequest)
                .where(WakeRequest.delivered_at.is_(None))
                .values(requested_at=start + timedelta(minutes=2 * n))
            )
            taken = take_wake(db, (cast.director,), start + timedelta(minutes=2 * n + 2))
        assert len(taken) <= 1
        woken += bool(taken)
    assert woken == 6
    # What waits is one line, about the last state.
    (last,) = _reasons(engine, cast.director)[-1:]
    assert last == f"Agent {cast.interim} of your team is now online."


def test_a_worker_that_comes_back_does_not_hide_the_tasks_it_left(
    engine: Engine, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wakes, "MAX_TASKS_NAMED", 2)
    worker = cast.bob.worker_id
    left = []
    for _ in range(3):
        left.append(_task(engine, cast.bob, status="in_progress", assignee_id=worker))
        _command(engine, cast.bob, "withdrawn")
        _command(engine, cast.bob, "resumed")
    about = [r for r in _reasons(engine, cast.interim) if str(worker) in r]
    assert about[-1].splitlines() == [
        f"Agent {worker} of your team is now online.",
        *(f"It left task {task_id}, which is ready again." for task_id in left[1:]),
    ]


def test_a_wake_carries_a_bounded_amount_of_text(
    engine: Engine, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine) as db, db.begin():
        take_wake(db, (cast.director,), datetime.now(UTC) + timedelta(hours=1))
        monkeypatch.setattr(wakes, "MAX_WAKE_BYTES", 500)
        for n in range(3):
            notify(db, cast.director, f"Event {n}")
        later = datetime.now(UTC) + timedelta(hours=1)
        assert [r.reason for r in take_wake(db, (cast.director,), later)] == ["Event 0", "Event 1"]
        assert [r.reason for r in take_wake(db, (cast.director,), later)] == ["Event 2"]


def test_a_stopped_agent_can_call_no_tool(client: TestClient, engine: Engine, cast: Cast) -> None:
    interim = Manager(client, cast.bob, cast.interim)
    interim.ok("get_team")
    _command(engine, cast.bob, "emergency_stop")
    interim.refused("get_team")
    _command(engine, cast.bob, "resumed")
    interim.ok("get_team")


@pytest.mark.parametrize("reconnects", [False, True])
def test_a_task_left_by_a_worker_does_not_go_straight_back_to_it(
    engine: Engine, cast: Cast, reconnects: bool
) -> None:
    task_id = _task(engine, cast.bob, status="in_progress", assignee_id=cast.bob.worker_id)
    book = OfferBook()
    with Session(engine) as db, db.begin():
        if reconnects:
            daemon_connected(db, cast.bob.daemon_id, "stopped", book)
            daemon_connected(db, cast.bob.daemon_id, "online", book)
        else:
            daemon_commanded(db, cast.bob.daemon_id, "withdrawn", book)
            daemon_commanded(db, cast.bob.daemon_id, "resumed", book)
        assert assign_for_daemon(db, cast.bob.daemon_id, book) == []
        assert [
            offer.task_id for offer in assign_for_daemon(db, cast.bob.daemon_id, OfferBook())
        ] == [task_id]


def test_the_goal_is_changed_by_an_owner_only_and_wakes_the_director(
    server_url: str, engine: Engine
) -> None:
    with make_world(server_url) as world:
        director = uuid.UUID(world.director())
        url = f"/api/projects/{world.project}/objective"
        body = {"objective": "Ship the beta"}
        for who, status in (("sam", 404), ("oda", 403), ("dan", 403), ("mia", 403), ("ada", 200)):
            assert world.api.call(world.users[who], "PUT", url, body).status_code == status
        assert world.api.call(world.users["ada"], "PUT", url, {"objective": " "}).status_code == 422
        assert "The humans changed the project's goal." in _reasons(engine, director)
        with Session(engine) as db:
            assert db.scalars(select(Project.objective)).one() == "Ship the beta"


# --- On the connection ---------------------------------------------------------------


def test_the_connection_carries_presence_withdrawal_and_wakes(
    client: TestClient, engine: Engine, cast: Cast
) -> None:
    held = _task(engine, cast.bob, status="in_progress", assignee_id=cast.bob.worker_id)
    with Session(engine) as db, db.begin():
        db.query(WakeRequest).delete()
        notify(db, cast.interim, "x")
        db.flush()
        db.execute(update(WakeRequest).values(requested_at=datetime.now(UTC) - timedelta(hours=1)))
    hello = {
        "type": "hello",
        "protocol": protocol.PROTOCOL_VERSION,
        "daemon_version": "0.0.0",
        "status": "paused",
    }
    headers = {"Authorization": f"Bearer {cast.bob.token}"}
    with client.websocket_connect(PATH, headers=headers) as ws:
        ws.send_json(hello)
        assert ws.receive_json()["type"] == "welcome"
        assert _presence(engine, cast.interim) == "paused"
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "wake", "project_agent_id": str(cast.interim)}
        assert ws.receive_json() == {"type": "pong"}
        ws.send_json({"type": "report", "event": "withdrawn"})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
    assert _status(engine, held).status == "ready"
    assert _presence(engine, cast.interim) == "stopped"
