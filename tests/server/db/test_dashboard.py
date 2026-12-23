"""The live view of a project and its tasks (issue #33)."""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, select, text, update
from sqlalchemy.orm import Session
from starlette.testclient import WebSocketDenialResponse, WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from swairm_server import dashboard
from swairm_server.auth import SESSION_COOKIE
from swairm_server.db.models import Approval, Delivery, Membership, Message, OperatorSession, Task
from swairm_server.ratelimit import SlidingWindowLimiter
from tests.server.db.test_agents import World, make_world

pytestmark = pytest.mark.db

ORIGIN = "https://testserver"
EVIL = "<script>alert(1)</script>"


@pytest.fixture
def world(server_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setattr(dashboard, "LOOK_SECONDS", 0.05)
    with make_world(server_url) as world:
        yield world


def _connect(
    world: World, who: str | None, origin: str | None = ORIGIN, project: str | None = None
) -> WebSocketTestSession:
    headers = {} if origin is None else {"Origin": origin}
    if who is not None:
        headers["Cookie"] = f"{SESSION_COOKIE}={world.users[who].token}"
    world.api.client.cookies.clear()
    url = f"/api/projects/{project or world.project}/live"
    return world.api.client.websocket_connect(url, headers=headers)


def _add(engine: Engine, *rows: Any) -> None:
    with Session(engine) as db, db.begin():
        db.add_all(rows)


def _close_code(ws: WebSocketTestSession) -> int:
    """The code of the server's close, after the views sent before it."""
    with pytest.raises(WebSocketDisconnect) as closed:
        while True:
            ws.receive_text()
    return closed.value.code


def test_the_view_is_sent_again_when_something_changes(world: World, engine: Engine) -> None:
    director = world.director()
    with _connect(world, "oda") as ws:
        view = ws.receive_json()
        assert (view["role"], view["project"]["status"]) == ("observer", "active")
        assert [agent["name"] for agent in view["agents"]] == ["director"]
        assert view["tasks"] == view["logbook"] == []
        _add(
            engine,
            Task(
                project_id=uuid.UUID(world.project),
                title=EVIL,
                description="d",
                manager_id=uuid.UUID(director),
                status="ready",
            ),
        )
        view = ws.receive_json()
        assert [(task["title"], task["status"]) for task in view["tasks"]] == [(EVIL, "ready")]
        assert view["task_counts"] == {"ready": 1}
        _add(
            engine,
            Message(
                project_id=uuid.UUID(world.project),
                channel="logbook",
                sender_id=uuid.UUID(director),
                sender_name="director",
                content=EVIL,
            ),
        )
        assert [m["written_by_an_agent"] for m in ws.receive_json()["logbook"]] == [EVIL]


def test_the_view_lists_what_waits_for_a_human(world: World, engine: Engine) -> None:
    director = world.director()
    with _connect(world, "oda") as ws:
        assert ws.receive_json()["approvals"] == []
        asked = datetime.now(UTC)
        common = {
            "project_id": uuid.UUID(world.project),
            "requested_by_id": uuid.UUID(director),
            "requested_by_name": "director",
            "requested_at": asked,
        }
        _add(
            engine,
            Approval(kind="plan", payload={"summary": "s", "tasks": []}, **common),
            Approval(kind="merge_main", commit_sha="a" * 40, **common),
        )
        view = ws.receive_json()
        assert view["waiting_approvals"] == 2
        shown = {row["kind"]: row for row in view["approvals"]}
        assert datetime.fromisoformat(shown["plan"]["takeover_at"]) == asked + timedelta(hours=24)
        assert shown["merge_main"]["takeover_at"] is None
        # What the agent wrote is read on the request's own page, apart.
        assert "payload" not in shown["plan"]


def test_the_view_holds_no_email_and_no_token(world: World) -> None:
    world.director()
    with _connect(world, "ada") as ws:
        text = json.dumps(ws.receive_json())
    for user in world.users.values():
        assert user.email not in text
    for token in world.tokens.values():
        assert token not in text


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example.org", f"{ORIGIN}.evil.org"])
def test_another_sites_page_cannot_connect(world: World, origin: str | None) -> None:
    with pytest.raises(WebSocketDenialResponse) as refused:
        _connect(world, "ada", origin).__enter__()
    assert refused.value.status_code == 403


def test_without_a_session_nothing_is_sent(world: World) -> None:
    with _connect(world, None) as ws, pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_text()
    assert closed.value.code == dashboard.CLOSE_SIGNED_OUT


def test_connections_without_a_session_are_soon_refused_unopened(world: World) -> None:
    for _ in range(dashboard.SIGNED_OUT_PER_MINUTE):
        with _connect(world, None) as ws:
            assert _close_code(ws) == dashboard.CLOSE_SIGNED_OUT
    with pytest.raises(WebSocketDenialResponse) as refused:
        _connect(world, None).__enter__()
    assert refused.value.status_code == 429
    # Someone signed in behind the same address is not concerned.
    with _connect(world, "ada") as ws:
        ws.receive_json()


def test_connections_count_in_the_rate_limit(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    app: Any = world.api.client.app
    monkeypatch.setattr(app.state.limiters, "requests", SlidingWindowLimiter(1, 60))
    with _connect(world, "ada") as ws:
        ws.receive_json()
    with pytest.raises(WebSocketDenialResponse) as refused:
        _connect(world, "ada").__enter__()
    assert refused.value.status_code == 429


def test_a_stranger_learns_nothing(world: World) -> None:
    for project in (world.project, str(uuid.uuid4())):
        with _connect(world, "sam", project=project) as ws:
            assert _close_code(ws) == dashboard.CLOSE_NOT_A_MEMBER


def test_the_connection_ends_with_the_session_or_the_membership(
    world: World, engine: Engine
) -> None:
    with _connect(world, "mia") as ws:
        ws.receive_json()
        assert world.api.call(world.users["mia"], "POST", "/api/auth/logout").status_code == 204
        assert _close_code(ws) == dashboard.CLOSE_SIGNED_OUT
    with _connect(world, "oda") as ws:
        ws.receive_json()
        with Session(engine) as db, db.begin():
            oda = uuid.UUID(world.users["oda"].id)
            db.delete(db.get_one(Membership, (uuid.UUID(world.project), oda)))
        assert _close_code(ws) == dashboard.CLOSE_NOT_A_MEMBER


def test_an_open_page_does_not_keep_its_operator_signed_in(world: World, engine: Engine) -> None:
    ada = uuid.UUID(world.users["ada"].id)
    mine = OperatorSession.operator_id == ada
    earlier = datetime.now(UTC) - timedelta(minutes=30)
    with Session(engine) as db, db.begin():
        db.execute(update(OperatorSession).where(mine).values(last_seen_at=earlier))
    with _connect(world, "ada") as ws:
        ws.receive_json()
        with Session(engine) as db, db.begin():
            assert db.scalars(select(OperatorSession.last_seen_at).where(mine)).one() == earlier
            db.execute(
                update(OperatorSession)
                .where(mine)
                .values(last_seen_at=earlier - timedelta(minutes=31))
            )
        assert _close_code(ws) == dashboard.CLOSE_SIGNED_OUT


def test_a_look_that_waits_gives_up(
    world: World, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dashboard, "LOOK_TIMEOUT_MS", 100)
    with engine.connect() as locker, locker.begin():
        locker.execute(text("LOCK TABLE task IN ACCESS EXCLUSIVE MODE"))
        with _connect(world, "ada") as ws:
            assert _close_code(ws) == 1011


def test_the_connection_takes_no_message(world: World) -> None:
    with _connect(world, "ada") as ws:
        ws.receive_json()
        ws.send_text("{}")
        assert _close_code(ws) == 1008


def test_an_operator_opens_so_many_views(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard, "MAX_VIEWS_PER_OPERATOR", 1)
    with _connect(world, "ada") as ws:
        ws.receive_json()
        with pytest.raises(WebSocketDenialResponse) as refused:
            _connect(world, "ada").__enter__()
        assert refused.value.status_code == 429
    with _connect(world, "ada") as ws:
        ws.receive_json()


def test_a_task_is_read_by_the_projects_members_only(world: World, engine: Engine) -> None:
    first, second, commit = uuid.uuid4(), uuid.uuid4(), "a" * 40
    project = uuid.UUID(world.project)
    _add(
        engine,
        Task(id=first, project_id=project, title="First", description="d", status="created"),
        Task(
            id=second,
            project_id=project,
            parent_task_id=None,
            title=EVIL,
            description=EVIL,
            status="in_review",
            deliverable_ref=commit,
        ),
    )
    _add(
        engine,
        Delivery(
            task_id=second,
            project_id=project,
            commit_sha=commit,
            final=True,
            status="checked",
            patch=b"diff",
            pull_number=7,
        ),
    )
    url = f"/api/projects/{world.project}/tasks"
    task = world.api.call(world.users["oda"], "GET", f"{url}/{second}").json()
    assert (task["title"], task["description"], task["commit"]) == (EVIL, EVIL, commit)
    assert (task["delivery_status"], task["pull_number"], task["patch_available"]) == (
        "checked",
        7,
        True,
    )
    assert world.api.call(world.users["oda"], "GET", f"{url}/{first}").json()["commit"] is None
    assert world.api.call(world.users["sam"], "GET", f"{url}/{second}").status_code == 404
    assert world.api.call(world.users["ada"], "GET", f"{url}/{uuid.uuid4()}").status_code == 404
    other = world.api.call(
        world.users["sam"],
        "POST",
        "/api/projects",
        {"name": "Other", "objective": "o", "workspace_type": "git", "workspace_ref": "r"},
    ).json()["id"]
    elsewhere = f"/api/projects/{other}/tasks/{second}"
    assert world.api.call(world.users["sam"], "GET", elsewhere).status_code == 404
