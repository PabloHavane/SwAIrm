"""Task offers, work in progress and withdrawal on the daemon's side (issue #82)."""

import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest

from swairm_daemon.control import LocalControl
from swairm_daemon.policy import CHECKLIST_VERSION, Policy
from swairm_daemon.tasks import NothingToSubmit, Tasks
from swairm_daemon.transfer import TransferError, TransferRefused, TransferTimedOut
from swairm_daemon.workspace import WorkspaceError, Workspaces
from swairm_shared.protocol import TaskOffer
from tests.daemon.test_workspace import commit, git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@dataclass
class FakeTransfer:
    base: Path
    fail_download: Exception | None = None
    fail_upload: Exception | None = None
    uploads: list[tuple[uuid.UUID, bytes, bool]] = field(default_factory=list)
    during_download: list[object] = field(default_factory=list)
    tool_answer: tuple[str, bool] | Exception = ('{"task": {}}', False)
    tool_calls: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    tool_arguments: list[dict[str, object]] = field(default_factory=list)
    for_agent: list[bool] = field(default_factory=list)

    def call_tool(
        self,
        task_id: uuid.UUID,
        tool: str,
        arguments: dict[str, object] | None = None,
        for_agent: bool = False,
    ) -> tuple[str, bool]:
        self.for_agent.append(for_agent)
        self.tool_calls.append((task_id, tool))
        self.tool_arguments.append(arguments or {})
        if isinstance(self.tool_answer, Exception):
            raise self.tool_answer
        return self.tool_answer

    def download_base(self, task_id: uuid.UUID, destination: Path) -> None:
        for action in self.during_download:
            action()  # type: ignore[operator]
        if self.fail_download is not None:
            raise self.fail_download
        shutil.copyfile(self.base, destination)

    def upload_work(self, task_id: uuid.UUID, bundle: bytes, final: bool) -> None:
        if self.fail_upload is not None:
            raise self.fail_upload
        self.uploads.append((task_id, bundle, final))


@pytest.fixture
def base_bundle(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    git("init", "-q", "-b", "develop", cwd=src)
    commit(src, "README.md", "hello")
    bundle = tmp_path / "base.bundle"
    git("bundle", "create", "-q", str(bundle), "develop", cwd=src)
    return bundle


@dataclass
class World:
    control: LocalControl
    tasks: Tasks
    transfer: FakeTransfer

    def reports(self) -> list[tuple[str, str | None]]:
        return [(r.event, r.reason) for r in self.control.outbox.take()]


@pytest.fixture
def world(tmp_path: Path, base_bundle: Path) -> World:
    home = tmp_path / "home"
    home.mkdir()
    policy = Policy(
        isolation_checklist=CHECKLIST_VERSION,
        workspace_root=str(tmp_path / "tasks"),
        allowed_tools=frozenset(
            {"wait_for_task", "submit_work", "get_my_task", "get_project_state", "report_failure"}
        ),
    )
    spaces = Workspaces(root=tmp_path / "tasks", state=tmp_path / "state", home=home)
    control = LocalControl(policy, abandon_workspace=spaces.abandon)
    transfer = FakeTransfer(base_bundle)
    tasks = Tasks(control, spaces, transfer)  # type: ignore[arg-type]
    control.send_work_in_progress = tasks.mark_withdrawn
    return World(control, tasks, transfer)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def offer() -> TaskOffer:
    return TaskOffer(
        task_id=uuid.uuid4(),
        agent_name="worker-1",
        agent_email="w@agents.example",
        title="Fix the login form",
        description="",
    )


def accepted(world: World) -> tuple[uuid.UUID, Path]:
    task = offer()
    assert world.tasks.accept(task) is True
    world.reports()
    return task.task_id, world.tasks.workspaces.get(task.task_id).path


# --- offers -----------------------------------------------------------------


def test_an_accepted_offer_gets_a_workspace_and_is_reported(world: World) -> None:
    task = offer()
    assert world.tasks.accept(task) is True
    workspace = world.tasks.workspaces.get(task.task_id)
    assert (workspace.path / "README.md").read_text() == "hello"
    assert world.control.has_task(task.task_id)
    assert world.tasks.claim(object()) == (task, workspace.path)
    assert world.reports() == [("task_accepted", None)]


def test_an_offer_over_quota_is_refused_by_the_gate(world: World) -> None:
    accepted(world)
    task = offer()
    assert world.tasks.accept(task) is False
    assert world.reports() == [("task_refused", "quota_reached")]
    with pytest.raises(WorkspaceError):
        world.tasks.workspaces.get(task.task_id)


@pytest.mark.parametrize("failure", [TransferRefused("404"), TransferError("network")])
def test_a_task_without_a_workspace_is_refused(world: World, failure: Exception) -> None:
    world.transfer.fail_download = failure
    task = offer()
    assert world.tasks.accept(task) is False
    assert not world.control.has_task(task.task_id)
    assert world.reports() == [("task_refused", "workspace_unavailable")]
    assert world.tasks.claim(object()) is None


def test_a_stop_while_the_workspace_is_made_abandons_it(world: World) -> None:
    world.transfer.during_download.append(world.control.emergency_stop)
    task = offer()
    assert world.tasks.accept(task) is False
    assert ("task_accepted", None) not in world.reports()
    with pytest.raises(WorkspaceError):
        world.tasks.workspaces.get(task.task_id)


@pytest.mark.anyio
async def test_offers_received_on_the_connection_are_handled() -> None:
    received: list[uuid.UUID] = []

    class Recorder(Tasks):
        def accept(self, task: TaskOffer) -> bool:
            received.append(task.task_id)
            return True

    tasks = Recorder(None, None, None)  # type: ignore[arg-type]
    first, second = offer(), offer()
    async with anyio.create_task_group() as group:
        group.start_soon(tasks.run_offers)
        tasks.on_offer(first)
        await anyio.sleep(0.05)
        tasks.on_offer(second)
        with anyio.fail_after(5):
            while len(received) < 2:
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()
    assert received == [first.task_id, second.task_id]


# --- work in progress -------------------------------------------------------


def test_work_is_sent_only_when_it_changed(world: World) -> None:
    task_id, path = accepted(world)
    assert world.tasks.send_work(task_id) is True
    assert world.transfer.uploads == []
    commit(path, "work.txt", "one")
    assert world.tasks.send_work(task_id) is True
    assert world.tasks.send_work(task_id) is True
    commit(path, "work.txt", "two")
    assert world.tasks.send_work(task_id) is True
    assert [(t, final) for t, _, final in world.transfer.uploads] == [(task_id, False)] * 2


def test_a_failed_upload_is_retried_next_time(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    world.transfer.fail_upload = TransferError("network")
    assert world.tasks.send_work(task_id) is False
    world.transfer.fail_upload = None
    assert world.tasks.send_work(task_id) is True
    assert len(world.transfer.uploads) == 1


def test_a_refused_workspace_ends_its_task_for_good(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    (path / ".git" / "hooks").mkdir()
    assert world.tasks.send_work(task_id) is False
    assert world.reports() == [("task_abandoned", "workspace_refused")]
    assert not world.control.has_task(task_id)
    assert path.exists()  # left for the operator
    assert world.tasks.send_work(task_id) is False
    assert world.reports() == []
    assert world.transfer.uploads == []


@pytest.mark.anyio
async def test_the_timer_sends_each_tasks_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise anyio.get_cancelled_exc_class()

    with pytest.raises(anyio.get_cancelled_exc_class()):
        await world.tasks.run_work_in_progress(15, sleep)
    assert sleeps == [900, 900]
    assert [t for t, _, _ in world.transfer.uploads] == [task_id]


# --- end of a task ----------------------------------------------------------


def test_submit_sends_the_final_work_then_removes_the_workspace(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    assert world.tasks.submit(task_id) is True
    assert [(t, final) for t, _, final in world.transfer.uploads] == [(task_id, True)]
    assert not path.exists()
    assert not world.control.has_task(task_id)


def test_submit_without_a_commit_sends_nothing(world: World) -> None:
    task_id, path = accepted(world)
    with pytest.raises(NothingToSubmit):
        world.tasks.submit(task_id)
    assert world.transfer.uploads == []
    assert path.exists()
    assert world.control.has_task(task_id)


def test_submit_keeps_the_task_when_the_upload_fails(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    world.transfer.fail_upload = TransferError("network")
    assert world.tasks.submit(task_id) is False
    assert path.exists()
    assert world.control.has_task(task_id)


@pytest.mark.anyio
async def test_a_withdrawal_sends_the_work_then_removes_the_workspace(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    world.control.withdraw()
    await world.tasks.send_withdrawn(10)
    assert [(t, final) for t, _, final in world.transfer.uploads] == [(task_id, False)]
    assert not path.exists()


@pytest.mark.anyio
async def test_a_withdrawal_that_cannot_send_keeps_the_workspace(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    world.transfer.fail_upload = TransferError("network")
    world.control.withdraw()
    await world.tasks.send_withdrawn(10)
    assert path.exists()
    with pytest.raises(WorkspaceError):
        world.tasks.workspaces.get(task_id)


def test_the_emergency_stop_abandons_the_workspace(world: World) -> None:
    task_id, path = accepted(world)
    world.control.emergency_stop()
    assert path.exists()
    with pytest.raises(WorkspaceError):
        world.tasks.workspaces.get(task_id)
    assert world.tasks.send_work(task_id) is False
    assert world.transfer.uploads == []


# --- after review of #85 ------------------------------------------------------


def test_work_the_server_refuses_ends_the_task_for_good(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    world.transfer.fail_upload = TransferRefused("404")
    assert world.tasks.send_work(task_id) is False
    assert world.reports() == [("task_abandoned", "work_refused")]
    assert not world.control.has_task(task_id)
    world.transfer.fail_upload = None
    assert world.tasks.send_work(task_id) is False
    assert world.transfer.uploads == []


@pytest.mark.parametrize("failure", [WorkspaceError("git failed to run"), OSError("disk full")])
def test_passing_bundle_failures_are_retried(
    world: World, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    workspace = world.tasks.workspaces.get(task_id)
    real = workspace.bundle

    def broken() -> bytes | None:
        raise failure

    monkeypatch.setattr(workspace, "bundle", broken)
    assert world.tasks.send_work(task_id) is False
    assert world.reports() == []
    assert world.control.has_task(task_id)
    monkeypatch.setattr(workspace, "bundle", real)
    assert world.tasks.send_work(task_id) is True
    assert len(world.transfer.uploads) == 1


def test_an_emergency_stop_during_bundling_sends_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    workspace = world.tasks.workspaces.get(task_id)
    real = workspace.bundle

    def stopped_meanwhile() -> bytes | None:
        data = real()
        world.control.emergency_stop()
        return data

    monkeypatch.setattr(workspace, "bundle", stopped_meanwhile)
    assert world.tasks.send_work(task_id) is False
    assert world.transfer.uploads == []


@pytest.mark.anyio
async def test_a_withdrawal_during_workspace_creation_reports_no_refusal(world: World) -> None:
    world.transfer.during_download.append(world.control.withdraw)
    task = offer()
    assert world.tasks.accept(task) is False
    await world.tasks.send_withdrawn(10)
    events = world.reports()
    assert ("task_abandoned", "workspace_refused") not in events
    assert ("task_accepted", None) not in events
    with pytest.raises(WorkspaceError):
        world.tasks.workspaces.get(task.task_id)


# --- agent sessions -------------------------------------------------------------


def test_a_task_is_bound_to_one_session(world: World) -> None:
    task_id, path = accepted(world)
    first, second = object(), object()
    claimed = world.tasks.claim(first)
    assert claimed is not None and claimed[1] == path
    assert world.tasks.claim(second) is None
    assert world.tasks.claim(first) == claimed  # the same task again, for its session
    assert world.tasks.bound_to(task_id, first)
    assert not world.tasks.bound_to(task_id, second)


def test_a_released_task_goes_to_the_next_session(world: World) -> None:
    task_id, _ = accepted(world)
    first, second = object(), object()
    world.tasks.claim(first)
    world.tasks.release(first)
    assert world.tasks.claim(second) is not None
    assert world.tasks.bound_to(task_id, second)


def test_a_stopped_task_is_never_handed_out(world: World) -> None:
    accepted(world)
    world.control.emergency_stop()
    assert world.tasks.claim(object()) is None


def test_a_submitted_task_is_no_longer_bound(world: World) -> None:
    task_id, _ = accepted(world)
    session = object()
    world.tasks.claim(session)
    commit(world.tasks.workspaces.get(task_id).path, "work.txt")
    assert world.tasks.submit(task_id) is True
    assert not world.tasks.bound_to(task_id, session)
    assert world.tasks.claim(session) is None


@pytest.mark.anyio
async def test_waiting_ends_on_a_task_a_timeout_or_a_stop(world: World) -> None:
    session = object()
    assert await world.tasks.wait_for(session, 0.01, lambda: True) is None
    assert await world.tasks.wait_for(session, 5, lambda: False) is None
    accepted(world)
    assert await world.tasks.wait_for(session, 5, lambda: True) is not None


def test_an_overdue_task_is_skipped_for_the_next_one(world: World) -> None:
    late, _ = accepted(world)
    world.control.clock = lambda: 10.0**9
    world.control.check_overdue()
    fresh, _ = accepted(world)  # the quota no longer counts the overdue task
    claimed = world.tasks.claim(object())
    assert claimed is not None and claimed[0].task_id == fresh
    assert late != fresh


def test_a_task_being_submitted_is_never_handed_out(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    world.tasks.claim(owner := object())
    world.tasks.release(owner)  # the agent hung up during the submission
    seen: list[object] = []
    upload = world.transfer.upload_work

    def watch(task: uuid.UUID, bundle: bytes, final: bool) -> None:
        seen.append(world.tasks.claim(object()))
        upload(task, bundle, final)

    world.transfer.upload_work = watch  # type: ignore[method-assign, assignment]
    assert world.tasks.submit(task_id) is True
    assert seen == [None]


@pytest.mark.anyio
async def test_uploads_that_keep_timing_out_wait_longer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, path = accepted(world)
    commit(path, "a.txt", "work")
    world.transfer.fail_upload = TransferTimedOut("408")
    tried: list[bool] = []

    async def sleep(_: float) -> None:
        if len(tried) == 12:
            raise EndOfTest
        tried.append(False)

    real = world.tasks.send_work

    def send_work(sent_id: uuid.UUID, final: bool = False) -> bool:
        tried[-1] = True
        return real(sent_id, final)

    monkeypatch.setattr(world.tasks, "send_work", send_work)
    with pytest.raises(EndOfTest):
        await world.tasks.run_work_in_progress(15, sleep)
    # Twice in a row, then after 1, 2 and 4 ticks.
    assert [n for n, sent in enumerate(tried) if sent] == [0, 1, 3, 6, 11]


class EndOfTest(Exception):
    pass


def test_a_submitted_task_is_held_until_it_is_forgotten(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id, path = accepted(world)
    commit(path, "a.txt", "work")
    seen: list[object] = []
    finish = world.control.finish_task

    def finish_task(done: uuid.UUID) -> None:
        seen.append(world.tasks.claim(object()))
        finish(done)

    monkeypatch.setattr(world.control, "finish_task", finish_task)
    assert world.tasks.submit(task_id) is True
    assert seen == [None]
