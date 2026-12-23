"""Bundle transfers between daemons and the server, against the development database."""

import hashlib
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from swairm_server import body_limits, bundles
from swairm_server.app import create_app
from swairm_server.auth import CSRF_HEADER, AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.db.models import (
    Agent,
    AuditEvent,
    Daemon,
    Membership,
    Project,
    ProjectAgent,
    Task,
)
from swairm_shared.protocol import BUNDLE_MEDIA_TYPE

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple"  # noqa: S105 (test account only)
COMMIT = "0123456789" * 4
BUNDLE = f"# v2 git bundle\n{COMMIT} refs/heads/task\n\nPACK....".encode()
LIMITS = {"requests_per_minute": 10_000, "auth_attempts_per_minute": 10_000}


@dataclass
class Setup:
    client: TestClient
    store: BundleStore
    token: str
    task_id: uuid.UUID
    project_id: uuid.UUID


def _daemon(client: TestClient, email: str) -> dict[str, str]:
    body = {"email": email, "password": PASSWORD, "display_name": email.split("@")[0]}
    client.post("/api/auth/register", json=body)
    login = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    csrf = {CSRF_HEADER: login.json()["csrf_token"]}
    daemon: dict[str, str] = client.post(
        "/api/daemons", json={"name": "laptop"}, headers=csrf
    ).json()
    client.cookies.clear()
    return daemon


def _assigned_task(engine: Engine, daemon_id: str, status: str = "in_progress") -> Task:
    """A project with one worker agent run by the daemon, and a task assigned to it."""
    with Session(engine) as db, db.begin():
        daemon = db.get(Daemon, uuid.UUID(daemon_id))
        assert daemon is not None
        project = Project(
            name="p",
            objective="o",
            workspace_ref="https://example.org/r.git",
            lead_owner_id=daemon.operator_id,
            lead_owner_name=daemon.operator_name,
        )
        db.add(project)
        db.flush()
        db.add(
            Membership(
                project_id=project.id,
                operator_id=daemon.operator_id,
                operator_name=daemon.operator_name,
                role="owner",
            )
        )
        db.flush()
        agent = Agent(
            operator_id=daemon.operator_id,
            operator_name=daemon.operator_name,
            daemon_id=daemon.id,
            name="worker-1",
            runtime="claude-code",
        )
        db.add(agent)
        db.flush()
        member = ProjectAgent(
            project_id=project.id, agent_id=agent.id, agent_name=agent.name, agent_role="worker"
        )
        db.add(member)
        db.flush()
        task = Task(
            project_id=project.id,
            title="t",
            description="d",
            assignee_id=member.id,
            assignee_name=agent.name,
            status=status,
        )
        db.add(task)
        db.flush()
        db.expunge(task)
        return task


@pytest.fixture
def setup(server_url: str, engine: Engine, tmp_path: Path) -> Iterator[Setup]:
    store = BundleStore(tmp_path / "bundles")
    app = create_app(server_url, AuthSettings(registration="open", **LIMITS), store)
    with TestClient(app, base_url="https://testserver") as client:
        daemon = _daemon(client, "ada@example.org")
        task = _assigned_task(engine, daemon["id"])
        yield Setup(client, store, daemon["token"], task.id, task.project_id)


def _put(
    setup: Setup,
    body: bytes = BUNDLE,
    task_id: uuid.UUID | None = None,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> int:
    response = setup.client.put(
        f"/api/daemon/tasks/{task_id or setup.task_id}/work",
        content=body,
        headers={
            "Authorization": f"Bearer {token or setup.token}",
            "Content-Type": BUNDLE_MEDIA_TYPE,
            **(headers or {}),
        },
    )
    return response.status_code


def test_work_is_kept_and_audited(setup: Setup, engine: Engine) -> None:
    assert _put(setup) == 204
    assert setup.store.work(setup.task_id).read_bytes() == BUNDLE
    assert setup.store.work(setup.task_id).stat().st_mode & 0o777 == 0o600
    newer = BUNDLE + b"more"
    response = setup.client.put(
        f"/api/daemon/tasks/{setup.task_id}/work?final=true",
        content=newer,
        headers={"Authorization": f"Bearer {setup.token}", "Content-Type": BUNDLE_MEDIA_TYPE},
    )
    assert response.status_code == 204
    assert setup.store.work(setup.task_id).read_bytes() == newer
    assert list(setup.store.work(setup.task_id).parent.iterdir()) == [
        setup.store.work(setup.task_id)
    ]
    with Session(engine) as db:
        events = db.scalars(
            select(AuditEvent)
            .where(AuditEvent.action == "task.work_received")
            .order_by(AuditEvent.id)
        ).all()
    assert [(e.actor_type, e.actor_name, e.target) for e in events] == [
        ("agent", "worker-1", f"task:{setup.task_id}")
    ] * 2
    assert events[1].details == {
        "final": True,
        "bytes": len(newer),
        "sha256": hashlib.sha256(newer).hexdigest(),
    }
    assert events[1].project_id == setup.project_id


def test_another_daemons_task_is_not_found(setup: Setup, engine: Engine) -> None:
    other = _daemon(setup.client, "grace@example.org")
    their_task = _assigned_task(engine, other["id"])
    assert _put(setup, task_id=their_task.id) == 404
    assert _put(setup, task_id=uuid.uuid4()) == 404
    assert not setup.store.work(their_task.id).exists()


@pytest.mark.parametrize("token", ["swd_unknown", "not-a-token", "x" * 200])
def test_bad_tokens_are_refused(setup: Setup, token: str) -> None:
    assert _put(setup, token=token) == 404


def test_a_revoked_daemon_is_refused(setup: Setup, engine: Engine) -> None:
    with Session(engine) as db, db.begin():
        db.execute(update(Daemon).values(revoked_at=Daemon.created_at))
    assert _put(setup) == 404


@pytest.mark.parametrize("status", ["ready", "done", "cancelled", "in_review"])
def test_tasks_not_in_progress_are_refused(setup: Setup, engine: Engine, status: str) -> None:
    with Session(engine) as db, db.begin():
        db.execute(update(Task).where(Task.id == setup.task_id).values(status=status))
    assert _put(setup) == 404


def test_uploads_are_checked(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _put(setup, body=b"not a bundle at all") == 422
    assert _put(setup, headers={"Content-Type": "application/octet-stream"}) == 415
    monkeypatch.setattr(bundles, "MAX_BUNDLE_BYTES", len(BUNDLE) - 1)
    assert _put(setup) == 413
    assert not setup.store.work(setup.task_id).exists()
    assert list(setup.store.work(setup.task_id).parent.iterdir()) == []


def test_browsers_are_refused(setup: Setup) -> None:
    assert _put(setup, headers={"Origin": "https://evil.example"}) == 403


def test_transfers_are_rate_limited_per_daemon(
    server_url: str, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundles, "TRANSFERS_PER_MINUTE", 2)
    store = BundleStore(tmp_path / "bundles")
    app = create_app(server_url, AuthSettings(registration="open", **LIMITS), store)
    with TestClient(app, base_url="https://testserver") as client:
        daemon = _daemon(client, "ada@example.org")
        task = _assigned_task(engine, daemon["id"])
        setup = Setup(client, store, daemon["token"], task.id, task.project_id)
        assert [_put(setup) for _ in range(3)] == [204, 204, 429]


def test_the_base_bundle_is_served_once_the_forge_provided_it(setup: Setup) -> None:
    url = f"/api/daemon/tasks/{setup.task_id}/base"
    headers = {"Authorization": f"Bearer {setup.token}"}
    assert setup.client.get(url, headers=headers).status_code == 404
    setup.store.base(setup.project_id).write_bytes(BUNDLE)
    response = setup.client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.content == BUNDLE
    assert response.headers["content-type"] == BUNDLE_MEDIA_TYPE
    assert response.headers["cache-control"] == "no-store"
    assert setup.client.get(url, headers={"Authorization": "Bearer swd_x"}).status_code == 404


def test_without_storage_the_routes_answer_503(
    server_url: str, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SWAIRM_BUNDLE_DIR", raising=False)
    app = create_app(server_url, AuthSettings(registration="open", **LIMITS))
    with TestClient(app, base_url="https://testserver") as client:
        daemon = _daemon(client, "ada@example.org")
        task = _assigned_task(engine, daemon["id"])
        response = client.get(
            f"/api/daemon/tasks/{task.id}/base",
            headers={"Authorization": f"Bearer {daemon['token']}"},
        )
        assert response.status_code == 503


def _stalled_put(
    setup: Setup, task_id: uuid.UUID, release: threading.Event, codes: list[int]
) -> None:
    """An upload that sends its first bytes, then waits for ``release``."""

    def body() -> Iterator[bytes]:
        # The test client reads this on the app's event loop: wait in short steps,
        # so that other requests are served meanwhile.
        yield BUNDLE[:10]
        for _ in range(500):
            if release.is_set():
                break
            time.sleep(0.02)
            yield b""
        yield BUNDLE[10:]

    response = setup.client.put(
        f"/api/daemon/tasks/{task_id}/work",
        content=body(),
        headers={
            "Authorization": f"Bearer {setup.token}",
            "Content-Type": BUNDLE_MEDIA_TYPE,
            "Content-Length": str(len(BUNDLE)),
        },
    )
    codes.append(response.status_code)


def test_an_upload_has_its_own_limits(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(body_limits, "BODY_SECONDS", 0.2)
    monkeypatch.setattr(body_limits, "BODY_BYTES", 5)
    release, codes = threading.Event(), list[int]()
    slow = threading.Thread(target=_stalled_put, args=(setup, setup.task_id, release, codes))
    slow.start()
    time.sleep(1)
    release.set()
    slow.join(10)
    assert codes == [204]


def test_a_stalled_upload_is_cut_and_leaves_nothing(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundles, "UPLOAD_SECONDS", 0.2)
    release, codes = threading.Event(), list[int]()
    stalled = threading.Thread(target=_stalled_put, args=(setup, setup.task_id, release, codes))
    stalled.start()
    time.sleep(1)
    release.set()
    stalled.join(10)
    assert codes == [408]
    assert list(setup.store.work(setup.task_id).parent.iterdir()) == []
    assert _put(setup) == 204  # the task is free again


def test_the_whole_instance_takes_so_many_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bundles, "MAX_UPLOADS", 2)
    slots = bundles.UploadSlots()
    places = [(uuid.uuid4(), uuid.uuid4(), uuid.uuid4()) for _ in range(3)]
    slots.acquire(*places[0])
    slots.acquire(*places[1])
    with pytest.raises(HTTPException) as refused:
        slots.acquire(*places[2])
    assert (refused.value.status_code, refused.value.headers) == (503, {"Retry-After": "60"})
    slots.release(*places[0])
    slots.acquire(*places[2])


def test_an_operator_leaves_places_to_the_others() -> None:
    """However many daemons they register."""
    assert bundles.MAX_UPLOADS_PER_OPERATOR <= bundles.MAX_UPLOADS // 4
    slots, operator = bundles.UploadSlots(), uuid.uuid4()
    for _ in range(bundles.MAX_UPLOADS_PER_OPERATOR):
        slots.acquire(operator, uuid.uuid4(), uuid.uuid4())
    with pytest.raises(HTTPException) as refused:
        slots.acquire(operator, uuid.uuid4(), uuid.uuid4())
    assert refused.value.status_code == 429
    slots.acquire(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())


def test_an_upload_waits_for_free_space(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(bundles, "MIN_FREE_BYTES", 2**62)
        assert _put(setup) == 503
    assert _put(setup) == 204
