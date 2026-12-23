"""The local gate: every tool call and task goes through the operator's policy and commands."""

import uuid

import anyio
import pytest

from swairm_daemon.control import MAX_PENDING_REPORTS, LocalControl, Outbox, Refused, State, guarded
from swairm_daemon.policy import CHECKLIST_VERSION, Policy
from swairm_shared.protocol import Report

POLICY = Policy(
    isolation_checklist=CHECKLIST_VERSION,
    workspace_root="/srv/tasks",
    allowed_tools=frozenset({"wait_for_task", "submit_work"}),
)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _control(policy: Policy | None = POLICY, **hooks: object) -> tuple[LocalControl, Clock]:
    clock = Clock()
    return LocalControl(policy, clock=clock, **hooks), clock  # type: ignore[arg-type]


def _reports(control: LocalControl) -> list[tuple[str, str | None]]:
    return [(r.event, r.reason) for r in control.outbox.take()]


def _refusal(action: object) -> str:
    with pytest.raises(Refused) as refused:
        action()  # type: ignore[operator]
    return refused.value.reason


@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (None, "policy_unavailable"),
        (POLICY.model_copy(update={"isolation_checklist": None}), "checklist_not_acknowledged"),
    ],
)
def test_without_a_usable_policy_nothing_is_served(policy: Policy | None, reason: str) -> None:
    control, _ = _control(policy)

    assert _refusal(lambda: control.check_tool("wait_for_task")) == reason
    assert _refusal(lambda: control.accept_task(uuid.uuid4())) == reason
    assert _reports(control) == [("task_refused", reason), ("tool_refused", reason)]


def test_only_allowed_tools_run() -> None:
    control, _ = _control()

    control.check_tool("wait_for_task")
    assert _refusal(lambda: control.check_tool("delete_everything")) == "tool_not_allowed"
    assert _refusal(lambda: control.check_tool("Not A Tool")) == "tool_not_allowed"
    reports = control.outbox.take()
    assert [(r.event, r.reason, r.tool) for r in reports] == [
        ("tool_refused", "tool_not_allowed", "delete_everything"),
        ("tool_refused", "tool_not_allowed", None),  # an invalid name is not reported
    ]


def test_tool_calls_are_tied_to_a_task_of_this_daemon() -> None:
    control, _ = _control()
    task = uuid.uuid4()
    control.accept_task(task)

    control.check_tool("submit_work", task)
    assert _refusal(lambda: control.check_tool("submit_work", uuid.uuid4())) == "unknown_task"


def test_the_concurrent_task_quota_refuses_new_tasks() -> None:
    control, _ = _control()
    first = uuid.uuid4()
    control.accept_task(first)

    assert _refusal(lambda: control.accept_task(uuid.uuid4())) == "quota_reached"
    assert _refusal(lambda: control.accept_task(first)) == "quota_reached"
    control.finish_task(first)
    control.accept_task(uuid.uuid4())


def test_overdue_tasks_are_marked_reported_once_and_no_longer_served() -> None:
    control, clock = _control()
    task = uuid.uuid4()
    control.accept_task(task)
    control.outbox.take()

    clock.now = POLICY.max_task_duration.total_seconds() - 1
    assert control.check_overdue() == []
    clock.now += 1
    assert control.check_overdue() == [task]
    assert control.check_overdue() == []

    assert _refusal(lambda: control.check_tool("submit_work", task)) == "task_overdue"
    assert _reports(control) == [("task_overdue", "task_overdue"), ("tool_refused", "task_overdue")]
    control.accept_task(uuid.uuid4())  # an overdue task no longer takes a slot


def test_pause_refuses_new_tasks_but_lets_current_ones_go_on() -> None:
    control, _ = _control()
    current = uuid.uuid4()
    control.accept_task(current)

    control.pause()
    control.check_tool("submit_work", current)
    control.finish_task(current)
    assert _refusal(lambda: control.accept_task(uuid.uuid4())) == "paused"
    control.resume()
    control.accept_task(uuid.uuid4())
    # The operator's commands go first.
    assert [event for event, _ in _reports(control)] == ["paused", "resumed", "task_refused"]


def test_withdrawal_sends_work_in_progress_first() -> None:
    sent: list[tuple[uuid.UUID, State]] = []
    control, _ = _control()

    def send(task_id: uuid.UUID) -> None:
        sent.append((task_id, control.state))
        raise OSError("network down")  # one failure does not stop the withdrawal

    control.send_work_in_progress = send
    task = uuid.uuid4()
    control.accept_task(task)

    control.withdraw()

    assert sent == [(task, State.RUNNING)]
    assert control.state is State.WITHDRAWN
    assert _refusal(lambda: control.check_tool("wait_for_task")) == "withdrawn"
    assert _refusal(lambda: control.accept_task(uuid.uuid4())) == "withdrawn"
    # The server is told once the work is sent: it then gives the tasks to others.
    assert "withdrawn" not in [event for event, _ in _reports(control)]
    control.withdrawal_done()
    assert [event for event, _ in _reports(control)] == ["withdrawn"]


def test_presence_tells_what_the_operator_decided() -> None:
    control, _ = _control()
    assert control.presence() == "online"
    control.pause()
    assert control.presence() == "paused"
    # While the work is being sent, its tasks are still held.
    control.withdraw()
    assert control.presence() == "paused"
    control.withdrawal_done()
    assert control.presence() == "stopped"
    assert LocalControl(None).presence() == "stopped"


def test_emergency_stop_cuts_every_tool_abandons_workspaces_and_reports() -> None:
    """Gate 1: the emergency stop immediately cuts every MCP tool."""
    abandoned: list[tuple[uuid.UUID, State]] = []
    control, _ = _control()

    def abandon(task_id: uuid.UUID) -> None:
        abandoned.append((task_id, control.state))

    control.abandon_workspace = abandon
    task = uuid.uuid4()
    control.accept_task(task)
    control.outbox.take()

    control.emergency_stop()

    # Tools are cut before any workspace is touched.
    assert abandoned == [(task, State.STOPPED)]
    for tool in POLICY.allowed_tools:
        assert _refusal(lambda tool=tool: control.check_tool(tool)) == "stopped"
    assert _refusal(lambda: control.check_tool("submit_work", task)) == "stopped"
    assert _refusal(lambda: control.accept_task(uuid.uuid4())) == "stopped"
    reports = control.outbox.take()
    assert [(r.event, r.task_id) for r in reports[:2]] == [
        ("task_abandoned", task),
        ("emergency_stop", None),
    ]


def test_the_emergency_stop_is_final() -> None:
    control, _ = _control()
    control.emergency_stop()

    control.resume()
    control.withdraw()

    assert control.state is State.STOPPED


def test_guarded_tools_run_only_with_the_gates_consent() -> None:
    control, _ = _control()
    calls: list[str] = []

    @guarded(control, "submit_work", task_id=lambda **kwargs: kwargs["task_id"])
    async def submit_work(*, task_id: uuid.UUID) -> str:
        calls.append("ran")
        return "ok"

    task = uuid.uuid4()
    control.accept_task(task)
    assert anyio.run(lambda: submit_work(task_id=task)) == "ok"
    control.emergency_stop()
    with pytest.raises(Refused):
        anyio.run(lambda: submit_work(task_id=task))
    assert calls == ["ran"]


def test_the_outbox_is_bounded_and_wakes_its_reader() -> None:
    outbox = Outbox()
    for _ in range(MAX_PENDING_REPORTS + 5):
        outbox.put(Report(event="tool_refused"))
    assert len(outbox.take()) == MAX_PENDING_REPORTS

    async def wait_then_put() -> float:
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: _put_later(outbox))
            start = anyio.current_time()
            await outbox.wait(10)
            waited = anyio.current_time() - start
        return waited

    assert anyio.run(wait_then_put) < 5


async def _put_later(outbox: Outbox) -> None:
    await anyio.sleep(0.01)
    outbox.put(Report(event="resumed"))


def test_commands_go_first_and_are_never_dropped_for_refusals() -> None:
    outbox = Outbox()
    for _ in range(MAX_PENDING_REPORTS + 50):
        outbox.put(Report(event="tool_refused", reason="tool_not_allowed"))
    outbox.put(Report(event="emergency_stop"))

    first = outbox.take(1)
    assert [r.event for r in first] == ["emergency_stop"]
    outbox.put_back(first)
    assert outbox.take(1) == first
    assert len(outbox) == MAX_PENDING_REPORTS


def test_a_looping_agent_does_not_push_task_events_out() -> None:
    outbox, task_id = Outbox(), uuid.uuid4()
    outbox.put(Report(event="task_accepted", task_id=task_id))
    for _ in range(MAX_PENDING_REPORTS + 50):
        outbox.put(Report(event="tool_called", tool="get_my_task"))
    # Even with no budget left for the trace of tool calls.
    assert outbox.take(5, 0) == [Report(event="task_accepted", task_id=task_id)]
    assert len(outbox.take()) == MAX_PENDING_REPORTS


def test_a_failing_cut_does_not_keep_the_stop_from_ending() -> None:
    def broken() -> None:
        raise OSError("no")

    control = LocalControl(POLICY, cut_transfers=broken)
    control.emergency_stop()
    assert control.state is State.STOPPED
    assert [report.event for report in control.outbox.take()] == ["emergency_stop"]
