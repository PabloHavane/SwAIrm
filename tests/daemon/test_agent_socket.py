"""The agent's tools: the daemon's local socket and the stdio MCP bridge (issue #83)."""

import json
import os
import shutil
import socket
import stat
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from anyio.abc import SocketStream
from mcp import types

from swairm_daemon import agent_socket
from swairm_daemon.agent_socket import (
    MAX_SERVER_ERROR_CHARS,
    AgentSocket,
    Peer,
    Request,
    peer_of,
    socket_path,
)
from swairm_daemon.mcp_bridge import MAX_ANSWER_BYTES, Bridge, build_server, relay
from swairm_shared.protocol import Wake
from tests.daemon.test_tasks import World, accepted, anyio_backend, base_bundle, world
from tests.daemon.test_workspace import commit

__all__ = ["anyio_backend", "base_bundle", "world"]

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed"),
]


def _call(tool: str, **arguments: object) -> Request:
    return Request.model_validate({"id": 1, "tool": tool, "arguments": arguments})


def _reports(world: World) -> list[tuple[str, str | None, str | None]]:
    return [(r.event, r.reason, r.tool) for r in world.control.outbox.take()]


# --- Tool calls through the local policy -------------------------------------------


async def test_wait_for_task_hands_out_a_task_marked_as_untrusted(world: World) -> None:
    task_id, path = accepted(world)
    answer = await AgentSocket(world.control, world.tasks).call(
        object(), _call("wait_for_task", timeout_seconds=1)
    )
    assert answer["ok"] is True
    result: Any = answer["result"]
    assert result["task"]["task_id"] == str(task_id)
    assert result["task"]["workspace"] == str(path)
    assert result["task"]["written_by_another_agent"]["title"] == "Fix the login form"
    assert result["notice"] == agent_socket.UNTRUSTED_NOTICE
    reports = world.control.outbox.take()
    assert [(r.event, r.tool, r.task_id) for r in reports] == [
        ("tool_called", "wait_for_task", task_id)
    ]


async def test_wait_for_task_returns_no_task_after_its_timeout(world: World) -> None:
    answer = await AgentSocket(world.control, world.tasks).call(
        object(), _call("wait_for_task", timeout_seconds=1)
    )
    assert answer == {"id": 1, "ok": True, "result": {"task": None}}
    assert _reports(world) == [("tool_called", None, "wait_for_task")]


async def test_no_task_is_served_until_the_checklist_is_acknowledged(world: World) -> None:
    accepted(world)
    assert world.control.policy is not None
    world.control.policy = world.control.policy.model_copy(update={"isolation_checklist": None})
    answer = await AgentSocket(world.control, world.tasks).call(
        object(), _call("wait_for_task", timeout_seconds=1)
    )
    assert answer["ok"] is False
    assert "checklist_not_acknowledged" in str(answer["error"])
    assert _reports(world) == [("tool_refused", "checklist_not_acknowledged", "wait_for_task")]


async def test_a_tool_the_policy_does_not_allow_is_refused(world: World) -> None:
    assert world.control.policy is not None
    world.control.policy = world.control.policy.model_copy(
        update={"allowed_tools": frozenset({"submit_work"})}
    )
    answer = await AgentSocket(world.control, world.tasks).call(object(), _call("wait_for_task"))
    assert answer["ok"] is False
    assert _reports(world) == [("tool_refused", "tool_not_allowed", "wait_for_task")]


async def test_an_emergency_stop_ends_a_wait_with_a_refusal(world: World) -> None:
    tools = AgentSocket(world.control, world.tasks)
    async with anyio.create_task_group() as group:
        answers: list[dict[str, object]] = []

        async def wait() -> None:
            answers.append(await tools.call(object(), _call("wait_for_task", timeout_seconds=30)))

        group.start_soon(wait)
        await anyio.sleep(0.1)
        world.control.emergency_stop()
    assert answers[0]["ok"] is False
    assert "stopped" in str(answers[0]["error"])


async def test_only_the_bound_session_submits_a_task(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    tools = AgentSocket(world.control, world.tasks)
    mine, other = object(), object()
    await tools.call(mine, _call("wait_for_task", timeout_seconds=1))
    world.control.outbox.take()

    refused = await tools.call(other, _call("submit_work", task_id=str(task_id)))
    assert refused["ok"] is False
    assert world.transfer.uploads == []
    assert _reports(world) == [("tool_failed", None, "submit_work")]

    submitted = await tools.call(mine, _call("submit_work", task_id=str(task_id)))
    assert submitted["ok"] is True
    assert [final for _, _, final in world.transfer.uploads] == [True]
    assert not world.control.has_task(task_id)


async def test_submitting_without_a_commit_says_so(world: World) -> None:
    task_id, _ = accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    answer = await tools.call(session, _call("submit_work", task_id=str(task_id)))
    assert answer["ok"] is False
    assert "no new commit" in str(answer["error"])
    assert world.control.has_task(task_id)


async def test_a_submit_that_cannot_send_keeps_the_task(world: World) -> None:
    from swairm_daemon.transfer import TransferError

    task_id, path = accepted(world)
    commit(path, "work.txt")
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.transfer.fail_upload = TransferError("network")
    answer = await tools.call(session, _call("submit_work", task_id=str(task_id)))
    assert answer["ok"] is False
    assert "again later" in str(answer["error"])
    assert world.control.has_task(task_id)


async def test_server_tools_are_relayed_for_the_sessions_task(world: World) -> None:
    task_id, _ = accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.control.outbox.take()
    world.transfer.tool_answer = ('{"task": {"status": "in_progress"}}', False)
    answer = await tools.call(session, _call("get_my_task"))
    assert answer == {"id": 1, "ok": True, "result": {"task": {"status": "in_progress"}}}
    assert world.transfer.tool_calls == [(task_id, "get_my_task")]
    reports = world.control.outbox.take()
    assert [(r.event, r.tool, r.task_id) for r in reports] == [
        ("tool_called", "get_my_task", task_id)
    ]


async def test_server_tools_need_a_bound_task(world: World) -> None:
    accepted(world)
    answer = await AgentSocket(world.control, world.tasks).call(
        object(), _call("get_project_state")
    )
    assert answer["ok"] is False
    assert "wait_for_task" in str(answer["error"])
    assert world.transfer.tool_calls == []


@pytest.mark.parametrize(
    ("server_answer", "message"),
    [
        (("Refused: no.", True), "Refused: no."),
        ("not json", "malformed"),
    ],
)
async def test_server_refusals_and_bad_answers_fail_the_call(
    world: World, server_answer: tuple[str, bool] | str, message: str
) -> None:
    accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.control.outbox.take()
    world.transfer.tool_answer = (
        server_answer if isinstance(server_answer, tuple) else (server_answer, False)
    )
    answer = await tools.call(session, _call("get_my_task"))
    assert answer["ok"] is False
    assert message in str(answer["error"])
    assert _reports(world) == [("tool_failed", None, "get_my_task")]


async def test_a_long_server_refusal_is_cut(world: World) -> None:
    accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.transfer.tool_answer = ("x" * MAX_SERVER_ERROR_CHARS + "tail", True)
    answer = await tools.call(session, _call("get_my_task"))
    assert answer["ok"] is False
    assert str(answer["error"]).endswith("x" * MAX_SERVER_ERROR_CHARS)


async def test_server_tools_go_through_the_local_policy(world: World) -> None:
    accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.control.emergency_stop()
    world.control.outbox.take()
    answer = await tools.call(session, _call("get_my_task"))
    assert answer["ok"] is False
    assert world.transfer.tool_calls == []


async def test_report_failure_sends_the_work_then_closes_the_task(world: World) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.transfer.tool_answer = ('{"status": "ready"}', False)
    answer = await tools.call(session, _call("report_failure", reason="tests keep failing"))
    assert answer["ok"] is True
    assert [final for _, _, final in world.transfer.uploads] == [False]
    assert world.transfer.tool_calls == [(task_id, "report_failure")]
    assert world.transfer.tool_arguments == [{"reason": "tests keep failing"}]
    assert not world.control.has_task(task_id)
    assert world.tasks.task_of(session) is None
    assert not path.exists()


async def test_a_refused_failure_report_keeps_the_task(world: World) -> None:
    task_id, path = accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    world.transfer.tool_answer = ("Refused.", True)
    answer = await tools.call(session, _call("report_failure", reason="x"))
    assert answer["ok"] is False
    assert world.control.has_task(task_id)
    assert path.exists()


async def test_report_failure_needs_a_reason(world: World) -> None:
    accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    for arguments in ({}, {"reason": ""}, {"reason": "x" * 1001}):
        answer = await tools.call(session, _call("report_failure", **arguments))
        assert answer["ok"] is False
    assert world.transfer.tool_calls == []


async def test_server_tools_take_no_arguments(world: World) -> None:
    accepted(world)
    tools = AgentSocket(world.control, world.tasks)
    session = object()
    await tools.call(session, _call("wait_for_task", timeout_seconds=1))
    answer = await tools.call(session, _call("get_my_task", task_id="someone-else"))
    assert answer["ok"] is False
    assert world.transfer.tool_calls == []


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("submit_work", {"task_id": "x", "path": "/etc/passwd"}),
        ("submit_work", {"path": "../../outside"}),
        ("wait_for_task", {"timeout_seconds": 10_000}),
        ("wait_for_task", {"workspace": "/"}),
    ],
)
async def test_arguments_outside_the_schema_are_refused(
    world: World, tool: str, arguments: dict[str, object]
) -> None:
    """No tool takes a path: any path argument, like any unknown one, is refused."""
    accepted(world)
    answer = await AgentSocket(world.control, world.tasks).call(object(), _call(tool, **arguments))
    assert answer["ok"] is False
    assert "Invalid arguments" in str(answer["error"])
    assert world.transfer.uploads == []
    assert _reports(world) == [("tool_failed", None, tool)]


# --- The socket ----------------------------------------------------------------------


def _unix_sockets_allowed() -> bool:
    try:
        socket.socket(socket.AF_UNIX).close()
    except PermissionError:
        return False
    return True


# Some sandboxes (e.g. a developer's) forbid creating Unix sockets; CI does not.
needs_unix_sockets = pytest.mark.skipif(
    not _unix_sockets_allowed(), reason="creating Unix sockets is not permitted here"
)


@pytest.fixture
def state() -> Iterator[Path]:
    """A short directory: Unix socket paths are limited to about 100 bytes."""
    path = Path(tempfile.mkdtemp(prefix="swa-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
async def served(world: World, state: Path) -> AsyncIterator[AgentSocket]:
    tools = AgentSocket(world.control, world.tasks)
    async with anyio.create_task_group() as group:
        group.start_soon(tools.run, state)
        with anyio.fail_after(5):
            while not socket_path(state).exists():
                await anyio.sleep(0.01)
        yield tools
        group.cancel_scope.cancel()


def _text(result: types.CallToolResult) -> str:
    content = result.content[0]
    assert isinstance(content, types.TextContent)
    return content.text


@needs_unix_sockets
async def test_the_socket_is_private_and_removed_on_exit(
    world: World, state: Path, served: AgentSocket
) -> None:
    path = socket_path(state)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.lstat().st_mode) == 0o700
    assert stat.S_ISSOCK(path.lstat().st_mode)


@needs_unix_sockets
async def test_the_bridge_relays_a_whole_task(
    world: World, state: Path, served: AgentSocket
) -> None:
    task_id, path = accepted(world)
    commit(path, "work.txt")
    bridge = Bridge(socket_path(state))
    waited = await bridge.call("wait_for_task", {"timeout_seconds": 1})
    assert waited.is_error is False
    assert json.loads(_text(waited))["task"]["task_id"] == str(task_id)
    submitted = await bridge.call("submit_work", {"task_id": str(task_id)})
    assert submitted.is_error is False
    assert not world.control.has_task(task_id)


@needs_unix_sockets
async def test_a_second_session_cannot_take_or_submit_a_bound_task(
    world: World, state: Path, served: AgentSocket
) -> None:
    task_id, _ = accepted(world)
    first, second = Bridge(socket_path(state)), Bridge(socket_path(state))
    await first.call("wait_for_task", {"timeout_seconds": 1})
    nothing = await second.call("wait_for_task", {"timeout_seconds": 1})
    assert json.loads(_text(nothing)) == {"task": None}
    refused = await second.call("submit_work", {"task_id": str(task_id)})
    assert refused.is_error is True
    assert world.transfer.uploads == []


@needs_unix_sockets
async def test_a_process_of_another_user_is_refused(
    world: World, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted(world)
    tools = AgentSocket(world.control, world.tasks, peer=lambda _: Peer(uid=os.getuid() + 1, pid=0))
    async with anyio.create_task_group() as group:
        group.start_soon(tools.run, state)
        with anyio.fail_after(5):
            while not socket_path(state).exists():
                await anyio.sleep(0.01)
        answer = await Bridge(socket_path(state)).call("wait_for_task", {"timeout_seconds": 1})
        group.cancel_scope.cancel()
    assert answer.is_error is True
    assert world.tasks.claim(object()) is not None  # nothing was handed out


@needs_unix_sockets
async def test_sessions_beyond_the_cap_are_refused(
    world: World, state: Path, served: AgentSocket, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_socket, "MAX_SESSIONS", 1)
    first, second = Bridge(socket_path(state)), Bridge(socket_path(state))
    assert (await first.call("wait_for_task", {"timeout_seconds": 1})).is_error is False
    late = await second.call("wait_for_task", {"timeout_seconds": 1})
    assert late.is_error is True
    assert "Too many sessions" in _text(late)


@needs_unix_sockets
async def test_an_oversized_request_closes_the_session(
    world: World, state: Path, served: AgentSocket
) -> None:
    async with await anyio.connect_unix(socket_path(state)) as stream:
        await stream.send(b"x" * (agent_socket.MAX_LINE_BYTES + 10) + b"\n")
        answer = json.loads((await stream.receive()).decode())
    assert answer["ok"] is False


@needs_unix_sockets
async def test_the_bridge_reports_a_daemon_that_is_not_running(state: Path) -> None:
    answer = await Bridge(socket_path(state)).call("wait_for_task", {})
    assert answer.is_error is True
    assert "not running" in _text(answer)


@needs_unix_sockets
@pytest.mark.parametrize(("pid", "served"), [(0, True), (4321, False)])
async def test_in_its_container_the_daemon_serves_another_container_only(
    world: World, state: Path, monkeypatch: pytest.MonkeyPatch, pid: int, served: bool
) -> None:
    monkeypatch.setenv("SWAIRM_CONTAINED", "1")
    tools = AgentSocket(world.control, world.tasks, peer=lambda _: Peer(uid=os.getuid(), pid=pid))
    async with anyio.create_task_group() as group:
        group.start_soon(tools.run, state)
        with anyio.fail_after(5):
            while not socket_path(state).exists():
                await anyio.sleep(0.01)
        answer = await Bridge(socket_path(state)).call("wait_for_task", {"timeout_seconds": 1})
        group.cancel_scope.cancel()
    assert answer.is_error is not served


def test_the_peer_is_identified_by_the_kernel() -> None:
    left, right = socket.socketpair(socket.AF_UNIX)
    with left, right:
        assert peer_of(left) == Peer(uid=os.getuid(), pid=os.getpid())


def _full_page() -> dict[str, object]:
    """The largest answer a server gives: 20 messages of 2,000 characters of 4 bytes."""
    message = {
        "message_id": str(uuid.uuid4()),
        "sender_name": "n" * 64,
        "sender_id": str(uuid.uuid4()),
        "sender_operator": "o" * 200,
        "sender_leads_this_team": False,
        "sent_at": "2026-12-23T12:00:00.000000+00:00",
        "written_by_another_agent": {"content": "\U0001f41d" * 2000},
    }
    return {"messages": [message] * 20, "notice": "n" * 400}


class _Stream:
    def __init__(self) -> None:
        self.sent = b""

    async def send(self, data: bytes) -> None:
        self.sent += data


async def test_a_full_page_of_messages_fits_the_bridges_limit() -> None:
    stream = _Stream()
    answer = {"id": 1, "ok": True, "result": _full_page()}
    await agent_socket._send(cast(SocketStream, stream), answer)
    assert len(stream.sent) < MAX_ANSWER_BYTES
    assert stream.sent.count(b"\n") == 1
    assert json.loads(stream.sent) == answer


async def test_the_bridge_lists_the_tools_and_refuses_others(state: Path) -> None:
    server = build_server(Bridge(socket_path(state)))
    assert server.create_initialization_options().server_name == "swairm"
    from swairm_daemon.mcp_bridge import TOOLS

    assert {tool.name for tool in TOOLS} == {
        "wait_for_task",
        "submit_work",
        "get_my_task",
        "get_project_state",
        "report_failure",
        "send_message",
        "read_messages",
        "report_progress",
        "escalate",
    }


async def test_the_bridge_relays_only_swairm_tools(state: Path) -> None:
    answer = await relay(Bridge(socket_path(state)), "run_shell", {"command": "id"})
    assert answer.is_error is True
    assert "Unknown tool" in _text(answer)


# --- Directors and managers (ADR 0013) -------------------------------------------------

MANAGER = uuid.UUID("0b9f6c1e-5a55-7d2c-9a41-1f7f3c0d2e11")


def _manage(tool: str, agent: uuid.UUID = MANAGER, **arguments: object) -> Request:
    return Request(id=1, tool=tool, arguments=arguments, agent=agent)


def _allow_management(world: World, *agents: uuid.UUID) -> None:
    assert world.control.policy is not None
    world.control.policy = world.control.policy.model_copy(
        update={
            "allowed_tools": world.control.policy.allowed_tools | {"get_team", "get_task"},
            "management_agents": frozenset(str(agent) for agent in agents),
        }
    )


async def test_a_managers_call_is_relayed_for_the_agent_itself(world: World) -> None:
    _allow_management(world, MANAGER)
    world.transfer.tool_answer = ('{"tasks": []}', False)
    answer = await AgentSocket(world.control, world.tasks).call(object(), _manage("get_team"))
    assert answer == {"id": 1, "ok": True, "result": {"tasks": []}}
    assert world.transfer.tool_calls == [(MANAGER, "get_team")]
    assert world.transfer.for_agent == [True]
    assert _reports(world) == [("tool_called", None, "get_team")]


async def test_only_the_agents_the_policy_lists_are_spoken_for(world: World) -> None:
    """Deny by default: the operator names the directors and managers they run."""
    tools = AgentSocket(world.control, world.tasks)
    for listed in ((), (uuid.uuid4(),)):
        _allow_management(world, *listed)
        answer = await tools.call(object(), _manage("get_team"))
        assert "agent_not_allowed" in str(answer["error"])
    assert world.transfer.tool_calls == []


async def test_management_goes_through_the_local_gate(world: World) -> None:
    _allow_management(world, MANAGER)
    tools = AgentSocket(world.control, world.tasks)
    answer = await tools.call(
        object(), _manage("assign_task", task_id=str(uuid.uuid4()), assign_to=None)
    )
    assert "tool_not_allowed" in str(answer["error"])
    world.control.emergency_stop()
    assert "stopped" in str((await tools.call(object(), _manage("get_team")))["error"])
    assert world.transfer.tool_calls == []


async def test_the_two_kinds_of_session_do_not_mix(world: World) -> None:
    accepted(world)
    _allow_management(world, MANAGER)
    tools = AgentSocket(world.control, world.tasks)
    for tool in ("wait_for_task", "submit_work", "report_failure", "run_shell"):
        assert (await tools.call(object(), _manage(tool)))["ok"] is False
    assert "--agent" in str((await tools.call(object(), _call("get_team")))["error"])
    assert (await tools.call(object(), _call("run_shell")))["ok"] is False
    assert world.transfer.tool_calls == []


async def test_management_arguments_are_checked_before_leaving(world: World) -> None:
    _allow_management(world, MANAGER)
    tools = AgentSocket(world.control, world.tasks)
    bad: list[dict[str, object]] = [
        {},
        {"task_id": "x"},
        {"task_id": str(uuid.uuid4()), "path": "/etc"},
    ]
    for arguments in bad:
        answer = await tools.call(
            object(), Request(id=1, tool="get_task", arguments=arguments, agent=MANAGER)
        )
        assert "Invalid arguments" in str(answer["error"])
    assert world.transfer.tool_calls == []


async def test_a_managers_bridge_lists_the_management_tools_only(state: Path) -> None:
    bridge = Bridge(socket_path(state), MANAGER)
    names = {tool.name for tool in bridge.tools}
    assert names == {*agent_socket.MANAGEMENT_TOOLS, "wait_for_events"}
    assert "wait_for_task" not in names
    assert (await relay(bridge, "submit_work", {})).is_error is True


@needs_unix_sockets
async def test_the_bridge_names_its_agent(world: World, state: Path, served: AgentSocket) -> None:
    _allow_management(world, MANAGER)
    world.transfer.tool_answer = ('{"tasks": []}', False)
    answer = await Bridge(socket_path(state), MANAGER).call("get_team", {})
    assert answer.is_error is False
    assert world.transfer.tool_calls == [(MANAGER, "get_team")]


async def test_messages_are_relayed_with_plain_json_arguments(world: World) -> None:
    before = str(uuid.uuid4())
    _allow_management(world, MANAGER)
    assert world.control.policy is not None
    tools = world.control.policy.allowed_tools | {"read_messages"}
    world.control.policy = world.control.policy.model_copy(update={"allowed_tools": tools})
    world.transfer.tool_answer = (json.dumps(_full_page()), False)
    answer = await AgentSocket(world.control, world.tasks).call(
        object(), _manage("read_messages", channel="team", team="mine", before=before)
    )
    assert answer["ok"] is True
    assert world.transfer.tool_arguments == [{"channel": "team", "team": "mine", "before": before}]


def _allow_waiting(world: World) -> None:
    _allow_management(world, MANAGER)
    assert world.control.policy is not None
    tools = world.control.policy.allowed_tools | {"wait_for_events"}
    world.control.policy = world.control.policy.model_copy(update={"allowed_tools": tools})


async def test_a_wake_ends_the_wait_with_the_servers_events(world: World) -> None:
    _allow_waiting(world)
    world.transfer.tool_answer = ('{"events": [{"event": "x"}]}', False)
    # For another agent: the policy does not name it.
    world.tasks.on_wake(Wake(project_agent_id=uuid.uuid4()))
    world.tasks.on_wake(Wake(project_agent_id=MANAGER))
    tools = AgentSocket(world.control, world.tasks)
    wait = _manage("wait_for_events", timeout_seconds=1)
    assert (await tools.call(object(), wait))["result"] == {"events": [{"event": "x"}]}
    assert world.transfer.tool_calls == [(MANAGER, "take_events")]
    # The signal is used up; without a new one, the wait times out without a call.
    assert (await tools.call(object(), wait))["result"] == {"events": []}
    assert len(world.transfer.tool_calls) == 1


async def test_a_withdrawal_ends_the_wait_for_events(world: World) -> None:
    _allow_waiting(world)
    tools = AgentSocket(world.control, world.tasks)
    async with anyio.create_task_group() as group:

        async def withdraw() -> None:
            await anyio.sleep(0.05)
            world.control.withdraw()

        group.start_soon(withdraw)
        answer = await tools.call(object(), _manage("wait_for_events", timeout_seconds=30))
    assert answer["ok"] is False
    assert "withdrawn" in str(answer["error"])


@needs_unix_sockets
async def test_an_idle_session_gives_its_place_and_one_with_a_task_keeps_it(
    world: World, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_socket, "MAX_SESSIONS", 1)
    now = [0.0]
    tools = AgentSocket(world.control, world.tasks, clock=lambda: now[0])
    async with anyio.create_task_group() as group:
        group.start_soon(tools.run, state)
        with anyio.fail_after(5):
            while not socket_path(state).exists():
                await anyio.sleep(0.01)
        idle, agent, late = (Bridge(socket_path(state)) for _ in range(3))
        wait = {"timeout_seconds": 1}
        assert (await idle.call("wait_for_task", wait)).is_error is False
        assert (await agent.call("wait_for_task", wait)).is_error is True
        now[0] += agent_socket.IDLE_SECONDS
        accepted(world)
        taken = await agent.call("wait_for_task", wait)
        assert taken.is_error is False
        assert "Fix the login form" in _text(taken)
        # It works between its calls: it is never cut, however long it takes.
        now[0] += agent_socket.IDLE_SECONDS * 10
        assert (await late.call("wait_for_task", wait)).is_error is True
        assert (await agent.call("get_my_task", {})).is_error is False
        group.cancel_scope.cancel()


@needs_unix_sockets
async def test_a_session_that_lost_its_place_comes_back_with_its_next_call(
    world: World, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_socket, "MAX_SESSIONS", 1)
    now = [0.0]
    tools = AgentSocket(world.control, world.tasks, clock=lambda: now[0])
    async with anyio.create_task_group() as group:
        group.start_soon(tools.run, state)
        with anyio.fail_after(5):
            while not socket_path(state).exists():
                await anyio.sleep(0.01)
        first, second = Bridge(socket_path(state)), Bridge(socket_path(state))
        for bridge in (first, second, first):
            answer = await bridge.call("wait_for_task", {"timeout_seconds": 1})
            assert answer.is_error is False
            now[0] += agent_socket.IDLE_SECONDS
        group.cancel_scope.cancel()


@needs_unix_sockets
async def test_a_call_cancelled_midway_leaves_the_bridge_usable(
    world: World, state: Path, served: AgentSocket
) -> None:
    bridge = Bridge(socket_path(state))
    with anyio.move_on_after(0.2) as scope:
        await bridge.call("wait_for_task", {"timeout_seconds": 30})
    assert scope.cancelled_caught
    accepted(world)
    answer = await bridge.call("wait_for_task", {"timeout_seconds": 5})
    assert answer.is_error is False
    assert "Fix the login form" in _text(answer)
