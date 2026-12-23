"""From an agent's bundle to the integration branch (issue #32, docs/hosting/forge.md).

The forge is a bare repository on disk and a fake for the pull requests: no network.
"""

import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from swairm_server import connector as connector_module
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings
from swairm_server.bundles import BundleStore
from swairm_server.connector import Connector, Job
from swairm_server.db.models import (
    Agent,
    Approval,
    AuditEvent,
    Daemon,
    Delivery,
    ForgeRepository,
    Membership,
    Project,
    ProjectAgent,
    Task,
    WakeRequest,
)
from swairm_server.deliveries import merges
from swairm_server.direction import daemon_commanded
from swairm_server.forge import Checks, ForgeError, Merge
from swairm_server.repository import Identity, Remote
from swairm_server.task_lifecycle import agent_identity
from swairm_shared.protocol import BUNDLE_MEDIA_TYPE
from tests.server.db.test_agents import World, make_world
from tests.server.db.test_bundles import LIMITS, _daemon
from tests.server.db.test_management import Manager
from tests.server.db.test_task_lifecycle import Team, _status, _task, _team
from tests.server.test_repository import Forge as Disk
from tests.server.test_repository import forge as disk_fixture
from tests.server.test_repository import git

pytestmark = pytest.mark.db
disk = disk_fixture
NAME = "ada/project"


@dataclass
class FakeForge:
    """Pull requests as a forge keeps them, on top of the repository on disk."""

    disk: Disk
    state: Checks = "passed"
    merge: Merge = "merged"
    down: bool = False
    pulls: dict[int, dict[str, Any]] = field(default_factory=dict)
    merged: list[tuple[int, str, str]] = field(default_factory=list)

    def remote(self, repository: str) -> Remote:
        if self.down:
            raise ForgeError("GitHub answered 503")
        assert repository == NAME
        return self.disk.remote

    def open_pull(self, repository: str, branch: str, title: str, body: str) -> int:
        number = len(self.pulls) + 1
        self.pulls[number] = {"branch": branch, "title": title, "body": body, "open": True}
        return number

    def close_pull(self, repository: str, number: int) -> None:
        self.pulls[number]["open"] = False

    def checks(self, repository: str, commit: str) -> Checks:
        return self.state

    def was_merged(self, repository: str, number: int, commit: str) -> bool:
        if self.down:
            raise ForgeError("GitHub answered 503")
        return any(done[:2] == (number, commit) for done in self.merged)

    def merge_pull(self, repository: str, number: int, commit: str, method: str) -> Merge:
        if self.merge == "merged":
            self.merged.append((number, commit, method))
        return self.merge


@dataclass
class Scene:
    client: TestClient
    engine: Engine
    team: Team
    forge: FakeForge
    connector: Connector
    store: BundleStore
    now: datetime

    def tick(self, after: timedelta = timedelta()) -> None:
        self.now += after
        self.connector.run_once()

    @property
    def author(self) -> Identity:
        with Session(self.engine) as db:
            member = db.get_one(ProjectAgent, self.team.worker_id)
            return Identity(*agent_identity(db.get_one(Agent, member.agent_id)))

    def work(self, files: dict[str, str | bytes], **task: Any) -> tuple[uuid.UUID, str]:
        """The worker submits these files for a new task."""
        task_id = _task(
            self.engine,
            self.team,
            status="in_progress",
            assignee_id=self.team.worker_id,
            assignee_name="worker-1",
            **task,
        )
        self.forge.disk.start()
        commit = self.forge.disk.commit(files, who=self.author)
        assert self.send(task_id) == 204
        return task_id, commit

    def send(self, task_id: uuid.UUID, final: bool = True) -> int:
        return self.client.put(
            f"/api/daemon/tasks/{task_id}/work?final={str(final).lower()}",
            content=self.forge.disk.bundle().read_bytes(),
            headers={
                "Authorization": f"Bearer {self.team.token}",
                "Content-Type": BUNDLE_MEDIA_TYPE,
            },
        ).status_code

    @property
    def manager(self) -> Manager:
        return Manager(self.client, self.team)

    def accept(self, task_id: uuid.UUID) -> Any:
        return self.manager.ok("review_deliverable", task_id=str(task_id), decision="accept")

    def delivery(self, task_id: uuid.UUID) -> Delivery:
        with Session(self.engine) as db:
            row = db.get_one(Delivery, task_id)
            db.expunge(row)
            return row

    def branches(self) -> dict[str, str]:
        lines = git(
            self.forge.disk.bare, "for-each-ref", "--format=%(refname:short) %(objectname)"
        ).splitlines()
        return {name: sha for name, sha in (line.split() for line in lines)}

    def actions(self) -> list[str]:
        with Session(self.engine) as db:
            rows = db.scalars(select(AuditEvent.action).order_by(AuditEvent.id))
            return [a for a in rows if a.startswith("task.") and a != "task.status_changed"]


@pytest.fixture
def scene(server_url: str, engine: Engine, tmp_path: Path, disk: Disk) -> Iterator[Scene]:
    store = BundleStore(tmp_path / "bundles")
    app = create_app(server_url, AuthSettings(registration="open", **LIMITS), store)
    server = create_engine(server_url)
    root = tmp_path / "server-forge"
    root.mkdir()
    with TestClient(app, base_url="https://testserver") as client:
        team = _team(engine, _daemon(client, "ada@example.org"))
        with Session(engine) as db, db.begin():
            db.add(ForgeRepository(project_id=team.project_id, forge="github", repository=NAME))
        fake = FakeForge(disk)
        connector = Connector(sessionmaker(server), store, root, {"github": fake})
        scene = Scene(client, engine, team, fake, connector, store, datetime.now(UTC))
        connector.clock = lambda: scene.now + timedelta(seconds=1)
        scene.tick()
        yield scene
    server.dispose()


# --- The ordinary way ----------------------------------------------------------------


def test_accepted_work_is_merged_into_the_integration_branch(scene: Scene) -> None:
    assert scene.store.base(scene.team.project_id).is_file()
    task_id, commit = scene.work({"b.txt": "b\n"}, title="Add b, closes #1 @ada")
    assert "still checking" in scene.manager.refused("read_deliverable", task_id=str(task_id))
    refused = scene.manager.refused("review_deliverable", task_id=str(task_id), decision="accept")
    assert "still checking" in refused
    scene.tick()
    scene.tick()
    branch = f"swairm/task-{task_id}"
    assert scene.branches()[branch] == commit
    (pull,) = scene.forge.pulls.values()
    assert pull["branch"] == branch
    assert not set("#@") & set(pull["title"])
    with Session(scene.engine) as db:
        (wake,) = db.scalars(select(WakeRequest.reason)).all()
    assert "waits for your review" in wake

    shown = scene.manager.ok("read_deliverable", task_id=str(task_id))
    assert (shown["commit"], shown["matched_rules"], shown["pages"]) == (commit, [], 1)
    assert "+b" in shown["written_by_another_agent"]["patch"]
    assert scene.accept(task_id)["status"] == "merging"
    # The forge has a moment to start its checks.
    scene.tick()
    assert scene.forge.merged == []
    scene.tick(timedelta(minutes=2))
    assert scene.forge.merged == [(1, commit, "merge")]
    assert _status(scene.engine, task_id).status == "done"
    assert scene.delivery(task_id).status == "merged"
    assert scene.actions() == [
        "task.work_received",
        "task.work_checked",
        "task.work_sent",
        "task.pull_opened",
        "task.merged",
    ]
    with Session(scene.engine) as db:
        merged = db.scalars(select(AuditEvent).where(AuditEvent.action == "task.merged")).one()
    assert merged.details == {
        "commit": commit,
        "agent": "worker-1",
        "operator": "ada",
        "pull": 1,
        "rules": [],
    }


def test_work_in_progress_reaches_its_branch_without_a_pull_request(scene: Scene) -> None:
    task_id = _task(
        scene.engine, scene.team, status="in_progress", assignee_id=scene.team.worker_id
    )
    scene.forge.disk.start()
    first = scene.forge.disk.commit({"b.txt": "b\n"}, who=scene.author)
    assert scene.send(task_id, final=False) == 204
    scene.tick()
    scene.tick()
    branch = f"swairm/task-{task_id}"
    assert (scene.branches()[branch], scene.forge.pulls) == (first, {})
    second = scene.forge.disk.commit({"c.txt": "c\n"}, who=scene.author)
    assert scene.send(task_id) == 204
    scene.tick()
    scene.tick()
    assert scene.branches()[branch] == second
    assert len(scene.forge.pulls) == 1


def test_a_new_attempt_gets_its_own_branch_and_closes_the_old_request(scene: Scene) -> None:
    task_id, first = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.manager.ok("review_deliverable", task_id=str(task_id), decision="return", comment="Again")
    with Session(scene.engine) as db, db.begin():
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status="in_progress", assignee_id=scene.team.worker_id)
        )
    scene.forge.disk.start()
    second = scene.forge.disk.commit({"c.txt": "c\n"}, who=scene.author)
    assert scene.send(task_id) == 204
    for _ in range(3):
        scene.tick()
    branch = f"swairm/task-{task_id}"
    assert scene.branches()[branch] == first
    assert scene.branches()[f"{branch}-2"] == second
    assert [pull["open"] for pull in scene.forge.pulls.values()] == [False, True]


# --- Sensitive work ------------------------------------------------------------------


def test_sensitive_work_is_merged_once_a_human_approved_it(scene: Scene) -> None:
    task_id, commit = scene.work({"uv.lock": "x\n"})
    scene.tick()
    scene.tick()
    assert scene.accept(task_id)["status"] == "awaiting_approval"
    with Session(scene.engine) as db:
        approval = db.scalars(select(Approval)).one()
        # What the human reads before they decide.
        assert merges(db, approval.project_id, ["S2"]) is True
        assert merges(db, approval.project_id, ["S1", "S2"]) is False
    assert (approval.commit_sha, approval.matched_rules) == (commit, ["S2"])
    assert (approval.analysis or {})["matches"] == {"S2": ["uv.lock"]}
    scene.tick(timedelta(minutes=5))
    assert scene.forge.merged == []


@pytest.fixture
def world(server_url: str) -> Iterator[World]:
    with make_world(server_url) as world:
        yield world


def _decide(scene: Scene, approval: Approval) -> int:
    """Ada, the only owner, approves in her session."""
    login = {"email": "ada@example.org", "password": "correct horse battery staple"}
    csrf = scene.client.post("/api/auth/login", json=login).json()["csrf_token"]
    code = scene.client.post(
        f"/api/projects/{approval.project_id}/approvals/{approval.id}/decision",
        json={"decision": "approve", "commit_sha": approval.commit_sha},
        headers={"X-CSRF-Token": csrf},
    ).status_code
    scene.client.cookies.clear()
    return code


@pytest.mark.parametrize(
    ("path", "status", "sent"),
    [("uv.lock", "merging", True), (".github/workflows/x.yml", "done", False)],
)
def test_what_an_approval_does(scene: Scene, path: str, status: str, sent: bool) -> None:
    """CI files never leave the server: the human who approves applies them."""
    task_id, _ = scene.work({path: "x\n"})
    scene.tick()
    scene.tick()
    assert (f"swairm/task-{task_id}" in scene.branches()) is sent
    scene.accept(task_id)
    with Session(scene.engine) as db:
        approval = db.scalars(select(Approval)).one()
    assert _decide(scene, approval) == 200
    assert _status(scene.engine, task_id).status == status
    scene.tick(timedelta(minutes=2))
    assert _status(scene.engine, task_id).status == "done"
    assert len(scene.forge.merged) == int(sent)
    assert (f"swairm/task-{task_id}" in scene.branches()) is sent


def test_unreadable_work_is_sent_only_after_a_human_approved_it(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("swairm_server.repository._ci_names", lambda git_dir: None)
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    branch = f"swairm/task-{task_id}"
    assert scene.delivery(task_id).matched_rules == ["S7"]
    scene.accept(task_id)
    scene.tick()
    assert branch not in scene.branches()
    with Session(scene.engine) as db:
        approval = db.scalars(select(Approval)).one()
    assert _decide(scene, approval) == 200
    scene.tick(timedelta(minutes=1))
    assert branch in scene.branches()
    scene.tick(timedelta(minutes=2))
    assert _status(scene.engine, task_id).status == "done"


def test_work_that_can_never_be_sent_does_not_stay_accepted_for_ever(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("swairm_server.repository._ci_names", lambda git_dir: None)
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.accept(task_id)
    with Session(scene.engine) as db:
        approval = db.scalars(select(Approval)).one()
    assert _decide(scene, approval) == 200
    scene.forge.down = True
    scene.tick(timedelta(hours=1))
    assert _status(scene.engine, task_id).status == "merging"
    scene.tick(timedelta(hours=24))
    task = _status(scene.engine, task_id)
    assert task.status == "ready"
    assert "within a day" in (task.feedback or "")


def test_a_merge_whose_answer_was_lost_is_found_after_the_deadline(scene: Scene) -> None:
    task_id, commit = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.accept(task_id)
    scene.forge.merged.append((1, commit, "merge"))
    scene.forge.down = True
    scene.tick(timedelta(hours=25))
    # The forge does not answer: nothing is concluded yet.
    assert _status(scene.engine, task_id).status == "merging"
    scene.forge.down = False
    scene.tick(timedelta(hours=1))
    assert _status(scene.engine, task_id).status == "done"


def test_a_forge_that_never_answers_does_not_hold_a_task_forever(scene: Scene) -> None:
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.accept(task_id)
    scene.forge.down = True
    scene.tick(timedelta(hours=25))
    assert _status(scene.engine, task_id).status == "merging"
    scene.tick(timedelta(hours=24))
    assert _status(scene.engine, task_id).status == "ready"


def test_a_project_gets_a_bounded_share_of_each_round(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connector_module, "MAX_JOBS_PER_PROJECT", 1)
    scene.work({"b.txt": "b\n"})
    other = _task(scene.engine, scene.team, status="in_review", assignee_id=scene.team.worker_id)
    with Session(scene.engine) as db, db.begin():
        db.add(
            Delivery(
                task_id=other,
                project_id=scene.team.project_id,
                commit_sha="a" * 40,
                final=True,
                next_try_at=scene.now - timedelta(hours=1),
            )
        )
    assert [job.task_id for job in scene.connector._jobs()] == [other]


def test_one_projects_heavy_work_leaves_time_to_the_others(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connector_module, "LONG_JOB_SECONDS", 0)
    first, _ = scene.work({"b.txt": "b\n"})
    second = _task(scene.engine, scene.team, status="in_review", assignee_id=scene.team.worker_id)
    with Session(scene.engine) as db, db.begin():
        db.add(
            Delivery(
                task_id=second,
                project_id=scene.team.project_id,
                commit_sha="a" * 40,
                final=True,
                next_try_at=scene.now + timedelta(milliseconds=500),
            )
        )
    advanced: list[uuid.UUID] = []

    def slow(job: Job) -> None:
        advanced.append(job.task_id)
        time.sleep(0.05)

    monkeypatch.setattr(scene.connector, "_advance", slow)
    scene.tick()
    assert advanced == [first]
    time.sleep(0.1)
    scene.tick()
    assert advanced == [first, first]


def test_the_projects_patterns_and_a_reviewers_flag(scene: Scene) -> None:
    with Session(scene.engine) as db, db.begin():
        db.execute(update(Project).values(sensitive_patterns=["b.*"]))
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.manager.ok(
        "request_approval",
        kind="sensitive_action",
        task_id=str(task_id),
        justification="Odd",
    )
    with Session(scene.engine) as db:
        assert db.scalars(select(Approval.matched_rules)).one() == ["S6", "flag"]


def test_a_review_by_the_authors_own_operator_needs_a_human(scene: Scene) -> None:
    """With another member in the project, someone else can look (ADR 0006)."""
    bob = _daemon(scene.client, "bob@example.org")
    with Session(scene.engine) as db, db.begin():
        daemon = db.get_one(Daemon, uuid.UUID(bob["id"]))
        db.add(
            Membership(
                project_id=scene.team.project_id,
                operator_id=daemon.operator_id,
                operator_name="bob",
                role="developer",
            )
        )
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    assert scene.accept(task_id)["status"] == "awaiting_approval"
    with Session(scene.engine) as db:
        approval = db.scalars(select(Approval)).one()
    assert approval.matched_rules == ["flag"]
    assert (approval.analysis or {})["same_operator_review"] is True


# --- Refusals ------------------------------------------------------------------------


def test_work_with_a_credential_goes_nowhere(scene: Scene) -> None:
    token = "ghp_" + "a1" * 18
    task_id, _ = scene.work({"b.txt": token})
    scene.tick()
    task = _status(scene.engine, task_id)
    assert (task.status, task.failure_count) == ("ready", 1)
    assert "GitHub token" in (task.feedback or "")
    assert f"swairm/task-{task_id}" not in scene.branches()
    with Session(scene.engine) as db:
        assert db.get_one(Delivery, task_id).patch is None
        events = db.scalars(select(AuditEvent.details)).all()
    assert token not in str(events) + str(task.feedback)


@pytest.mark.parametrize(
    ("checks", "merge", "after", "why"),
    [
        ("failed", "merged", timedelta(minutes=2), "checks failed"),
        ("passed", "conflict", timedelta(minutes=2), "conflicts"),
        ("passed", "moved", timedelta(minutes=2), "changed or closed"),
        ("none", "merged", timedelta(hours=25), "within a day"),
        ("passed", "refused", timedelta(hours=25), "within a day"),
    ],
)
def test_what_cannot_be_merged_goes_back_to_the_team(
    scene: Scene, checks: Checks, merge: Merge, after: timedelta, why: str
) -> None:
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.accept(task_id)
    scene.forge.state, scene.forge.merge = checks, merge
    scene.tick(after)
    task = _status(scene.engine, task_id)
    assert (task.status, task.failure_count, scene.forge.merged) == ("ready", 1, [])
    assert why in (task.feedback or "")


@pytest.mark.parametrize(("required", "merged"), [(True, 0), (False, 1)])
def test_without_any_check_only_an_explicit_setting_merges(
    scene: Scene, required: bool, merged: int
) -> None:
    with Session(scene.engine) as db, db.begin():
        db.execute(update(ForgeRepository).values(requires_checks=required))
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.accept(task_id)
    scene.forge.state = "none"
    scene.tick(timedelta(minutes=5))
    assert len(scene.forge.merged) == merged


def test_an_emergency_stop_takes_an_accepted_merge_back(scene: Scene) -> None:
    task_id, _ = scene.work({"b.txt": "b\n"})
    scene.tick()
    scene.tick()
    scene.accept(task_id)
    with Session(scene.engine) as db, db.begin():
        daemon_commanded(db, scene.team.daemon_id, "emergency_stop")
    scene.tick(timedelta(minutes=5))
    assert scene.forge.merged == []
    assert _status(scene.engine, task_id).status == "in_review"


def test_a_forge_that_is_down_delays_and_loses_nothing(scene: Scene) -> None:
    task_id, commit = scene.work({"b.txt": "b\n"})
    scene.forge.down = True
    scene.tick()
    waiting = scene.delivery(task_id)
    assert (waiting.status, waiting.error_count) == ("received", 1)
    assert waiting.detail == "GitHub answered 503"
    scene.forge.down = False
    # Not before its turn.
    scene.tick()
    assert scene.delivery(task_id).status == "received"
    scene.tick(timedelta(minutes=1))
    scene.tick()
    assert scene.branches()[f"swairm/task-{task_id}"] == commit


# --- Humans and the administrator ----------------------------------------------------


def test_only_the_databases_owner_connects_a_repository(
    scene: Scene, server_url: str, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = create_engine(server_url)
    with pytest.raises(ProgrammingError), server.begin() as connection:
        connection.execute(text("UPDATE forge_repository SET repository = 'eve/x'"))
    with pytest.raises(ProgrammingError), server.begin() as connection:
        connection.execute(text("DELETE FROM delivery"))
    server.dispose()
    project = str(scene.team.project_id)
    task_id, _ = scene.work({"b.txt": "b\n"})
    monkeypatch.setenv("SWAIRM_DATABASE_URL", database_url)
    connect = ["connect", "--project", project, "--repository"]
    # Not while work for the other repository waits.
    assert connector_module.main([*connect, "Ada/Other"]) == 1
    with Session(scene.engine) as db, db.begin():
        db.execute(update(Task).where(Task.id == task_id).values(status="cancelled"))
    assert connector_module.main([*connect, "Ada/Other", "--no-checks-required"]) == 0
    assert connector_module.main([*connect, "not a name"]) == 2
    assert (
        connector_module.main(["connect", "--project", str(uuid.uuid4()), "--repository", "a/b"])
        == 1
    )
    with Session(scene.engine) as db:
        link = db.scalars(select(ForgeRepository)).one()
        assert (link.repository, link.requires_checks) == ("ada/other", False)
        assert db.scalar(select(func.count()).select_from(Delivery)) == 0
    assert connector_module.main(["disconnect", "--project", project]) == 0
    assert connector_module.main(["disconnect", "--project", project]) == 1


def test_a_repository_serves_one_project(
    world: World, engine: Engine, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SWAIRM_DATABASE_URL", database_url)
    other = world.api.call(
        world.users["ada"],
        "POST",
        "/api/projects",
        {"name": "q", "objective": "o", "workspace_ref": "r"},
    ).json()["id"]
    assert (
        connector_module.main(["connect", "--project", world.project, "--repository", "a/b"]) == 0
    )
    assert connector_module.main(["connect", "--project", other, "--repository", "A/B"]) == 1


def test_who_sets_the_sensitive_patterns(world: World) -> None:
    url = f"/api/projects/{world.project}/sensitive-patterns"
    body = {"patterns": ["src/security/*", "src/security/*", "docs/decisions/"]}
    for who, code in (("sam", 404), ("oda", 403), ("dan", 403), ("mia", 200), ("ada", 200)):
        assert world.api.call(world.users[who], "PUT", url, body).status_code == code
    info = world.api.call(world.users["oda"], "GET", f"/api/projects/{world.project}/forge").json()
    assert info == {
        "forge": None,
        "repository": None,
        "target_branch": None,
        "requires_checks": None,
        "sensitive_patterns": ["src/security/*", "docs/decisions/"],
    }
    for wrong in (["a\nb"], [""], ["x"] * 51, ["x" * 201]):
        answer = world.api.call(world.users["ada"], "PUT", url, {"patterns": wrong})
        assert answer.status_code == 422


def test_members_read_the_patch_of_a_named_commit(scene: Scene) -> None:
    task_id, commit = scene.work({"b.txt": "<script>\n"})
    scene.tick()
    url = f"/api/projects/{scene.team.project_id}/tasks/{task_id}/patch"
    assert scene.client.get(url, params={"commit": commit}).status_code == 401
    login = {"email": "ada@example.org", "password": "correct horse battery staple"}
    scene.client.post("/api/auth/login", json=login)
    answer = scene.client.get(url, params={"commit": commit})
    assert (answer.status_code, "+<script>" in answer.text) == (200, True)
    assert answer.headers["content-type"] == "text/plain; charset=utf-8"
    assert answer.headers["content-disposition"].startswith("attachment")
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert scene.client.get(url, params={"commit": "b" * 40}).status_code == 404
