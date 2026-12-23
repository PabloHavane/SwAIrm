"""The daemon's connection: handshake, heartbeat, validation and reconnection."""

import ast
import asyncio
import socket
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus, SecurityError
from websockets.http11 import Response

import swairm_daemon
from swairm_daemon import link
from swairm_daemon.config import Settings
from swairm_daemon.control import Outbox
from swairm_daemon.link import MAX_OFFERS_PER_HEARTBEAT, Channel, Stopped, backoff, run, session
from swairm_shared import protocol
from swairm_shared.protocol import Pong, ProtocolError, Report, TaskOffer, Welcome

pytestmark = pytest.mark.anyio
TOKEN = "swd_x"  # noqa: S105 (not a real token)
SETTINGS = Settings(url="wss://swairm.example.org/api/daemon/connect", token=TOKEN)
WELCOME = protocol.encode(
    Welcome(protocol=protocol.PROTOCOL_VERSION, daemon_id=uuid.uuid4(), heartbeat_seconds=20)
)
PONG = protocol.encode(Pong())


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Script:
    """A fake connection that answers with scripted frames, then hangs."""

    def __init__(self, *replies: str | bytes) -> None:
        self.replies = list(replies)
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def recv(self) -> str | bytes:
        if self.replies:
            return self.replies.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


class Done(Exception):
    pass


def _stop_after(count: int, delays: list[float]) -> Callable[[float], Any]:
    async def sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= count:
            raise Done

    return sleep


async def test_a_session_says_hello_then_pings_every_heartbeat() -> None:
    channel = Script(WELCOME, PONG, PONG)
    delays: list[float] = []
    welcomed: list[Welcome] = []

    with pytest.raises(Done):
        await session(channel, welcomed.append, _stop_after(2, delays))

    assert [protocol.parse_daemon_message(m).type for m in channel.sent] == [
        "hello",
        "ping",
        "ping",
    ]
    assert len(welcomed) == 1
    assert delays == [20, 20]


async def test_pending_reports_are_sent_before_each_ping() -> None:
    outbox = Outbox()
    outbox.put(Report(event="emergency_stop"))
    channel = Script(WELCOME, PONG)

    with pytest.raises(Done):
        await session(channel, wait=_stop_after(1, []), outbox=outbox)

    assert [protocol.parse_daemon_message(m).type for m in channel.sent] == [
        "hello",
        "report",
        "ping",
    ]
    assert len(outbox) == 0


async def test_reports_stay_below_the_servers_limit() -> None:
    outbox = Outbox()
    for _ in range(40):
        outbox.put(Report(event="tool_refused", reason="tool_not_allowed"))
    channel = Script(WELCOME, PONG)

    with pytest.raises(Done):
        await session(channel, outbox=outbox, clock=lambda: 0.0, wait_urgent=_stop_after(1, []))

    sent = [protocol.parse_daemon_message(m).type for m in channel.sent]
    assert sent.count("report") == link.OTHER_REPORTS_PER_MINUTE
    assert len(outbox) == 40 - link.OTHER_REPORTS_PER_MINUTE


@pytest.mark.parametrize("event", ["tool_refused", "task_refused"])
async def test_a_flood_does_not_delay_an_emergency_stop(
    event: Literal["tool_refused", "task_refused"],
) -> None:
    """Once the other reports have spent their budget, a command still leaves at once."""
    outbox = Outbox()
    for _ in range(40):
        outbox.put(Report(event=event, reason="tool_not_allowed"))
    channel = Script(WELCOME, PONG, PONG)
    waits: list[float] = []

    async def stop_arrives(timeout: float) -> None:
        waits.append(timeout)
        if len(waits) == 1:
            outbox.put(Report(event="emergency_stop"))
            await outbox.wait(timeout, urgent_only=True)  # returns at once
            return
        raise Done

    with pytest.raises(Done):
        await session(channel, outbox=outbox, clock=lambda: 0.0, wait_urgent=stop_arrives)

    reports = [protocol.parse_daemon_message(m) for m in channel.sent]
    events = [m.event for m in reports if isinstance(m, Report)]
    assert events[link.OTHER_REPORTS_PER_MINUTE] == "emergency_stop"
    assert events.count(event) == link.OTHER_REPORTS_PER_MINUTE


async def test_unsent_reports_wait_for_the_next_connection() -> None:
    class Broken(Script):
        async def send(self, message: str) -> None:
            if '"report"' in message:
                raise OSError("connection lost")
            await super().send(message)

    outbox = Outbox()
    outbox.put(Report(event="paused"))

    with pytest.raises(OSError):
        await session(Broken(WELCOME), outbox=outbox)
    assert [report.event for report in outbox.take()] == ["paused"]


@pytest.mark.parametrize(
    "replies",
    [
        ('{"type": "welcome"}',),
        ('{"type": "run", "command": "x"}',),
        (b"\x00",),
        (PONG,),  # a pong before the welcome
        (WELCOME, WELCOME),  # a welcome instead of a pong
        (WELCOME, '{"type": "error", "code": "malformed_message"}'),
    ],
)
async def test_unexpected_or_malformed_server_messages_end_the_session(
    replies: tuple[str | bytes, ...],
) -> None:
    with pytest.raises(ProtocolError):
        await session(Script(*replies), wait=_stop_after(10, []))


async def test_an_unsupported_protocol_stops_the_daemon() -> None:
    with pytest.raises(Stopped, match="update"):
        await session(Script('{"type": "error", "code": "unsupported_protocol"}'))


async def test_a_silent_server_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protocol, "HELLO_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(TimeoutError):
        await session(Script())


async def test_a_hostile_heartbeat_does_not_make_the_daemon_spin() -> None:
    fast = protocol.encode(
        Welcome(protocol=protocol.PROTOCOL_VERSION, daemon_id=uuid.uuid4(), heartbeat_seconds=1)
    )
    delays: list[float] = []
    with pytest.raises(Done):
        await session(Script(fast, PONG), wait=_stop_after(1, delays))
    assert delays == [link.MIN_HEARTBEAT_SECONDS]


def test_backoff_grows_exponentially_and_is_capped() -> None:
    assert [backoff(n, lambda: 1.0) for n in range(8)] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert backoff(100, lambda: 1.0) == 60
    assert backoff(5, lambda: 0.0) == link.BACKOFF_BASE_SECONDS


def _refused(status: int) -> InvalidStatus:
    return InvalidStatus(Response(status, "", Headers()))


def _connector(*failures: BaseException) -> Callable[[str, str], Any]:
    remaining = list(failures)

    @asynccontextmanager
    async def connect(url: str, token: str) -> AsyncIterator[Channel]:
        assert (url, token) == (SETTINGS.url, SETTINGS.token)
        if remaining:
            raise remaining.pop(0)
        yield Script()

    return connect


async def test_lost_connections_are_retried_with_backoff() -> None:
    delays: list[float] = []
    connector = _connector(OSError(), _refused(503), _refused(429), TimeoutError())

    with pytest.raises(Done):
        await run(SETTINGS, connector, _stop_after(4, delays), rng=lambda: 1.0)

    assert delays == [1, 2, 4, 8]


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_token_stops_the_daemon(status: int) -> None:
    with pytest.raises(Stopped, match="revoked"):
        await run(SETTINGS, _connector(_refused(status)), _stop_after(5, []))


async def test_a_session_error_reconnects() -> None:
    @asynccontextmanager
    async def connect(url: str, token: str) -> AsyncIterator[Channel]:
        yield Script('{"type": "nonsense"}')

    delays: list[float] = []
    with pytest.raises(Done):
        await run(SETTINGS, connect, _stop_after(2, delays), rng=lambda: 1.0)
    assert delays == [1, 2]


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_refused(status: int) -> None:
    """The token goes to the configured server only, never where a redirect points."""
    channel = link.open_channel(SETTINGS.url, SETTINGS.token)
    redirect = InvalidStatus(Response(status, "", Headers({"Location": "wss://elsewhere/"})))

    refused = channel.process_redirect(redirect)  # type: ignore[attr-defined]

    assert isinstance(refused, SecurityError)


def test_other_handshake_errors_are_kept() -> None:
    channel = link.open_channel(SETTINGS.url, SETTINGS.token)
    error = _refused(503)

    assert channel.process_redirect(error) is error  # type: ignore[attr-defined]


# --- The daemon opens no listening port ------------------------------------------------


async def test_the_daemon_only_connects_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real client against an unreachable server: it connects, never listens."""
    listened: list[object] = []
    connected: list[object] = []
    real_connect = socket.socket.connect

    def listen(self: socket.socket, *args: object) -> None:
        listened.append(args)
        raise AssertionError("the daemon must not listen")

    def connect(self: socket.socket, address: Any) -> None:
        connected.append(address)
        real_connect(self, address)

    async def create_server(*args: object, **kwargs: object) -> None:
        listened.append(args)
        raise AssertionError("the daemon must not serve")

    monkeypatch.setattr(socket.socket, "listen", listen)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_server", create_server)
    settings = Settings(url="wss://127.0.0.1:9/api/daemon/connect", token=TOKEN)

    with pytest.raises(Done):
        await run(settings, link.open_channel, _stop_after(2, []))

    assert connected
    assert not listened


_SERVING_NAMES = {
    "listen",
    "bind",
    "create_server",
    "start_server",
    "serve",
    "start_unix_server",
    "create_tcp_listener",
    "create_unix_listener",
    "create_udp_socket",
    "create_connected_udp_socket",
    "AF_INET",
    "AF_INET6",
}
# The one exception: the agent's tools, on a local Unix socket (ADR 0005).
_AGENT_SOCKET_NAMES = {"create_unix_listener", "serve"}


def _serving_names(path: Path) -> list[str]:
    return [
        f"{path.name}:{getattr(node, 'lineno', 0)} {name}"
        for node in ast.walk(ast.parse(path.read_text()))
        for name in [
            node.attr
            if isinstance(node, ast.Attribute)
            else node.id
            if isinstance(node, ast.Name)
            else node.name
            if isinstance(node, ast.alias)
            else None
        ]
        if name in _SERVING_NAMES
    ]


def test_the_daemon_code_never_serves() -> None:
    """A static check, in case a future path is not exercised by the test above."""
    root = Path(swairm_daemon.__file__).parent
    found = [
        name
        for path in root.rglob("*.py")
        if path.name != "agent_socket.py"
        for name in _serving_names(path)
    ]
    assert found == []


def test_the_agent_socket_serves_a_unix_socket_only() -> None:
    path = Path(swairm_daemon.__file__).parent / "agent_socket.py"
    used = {entry.rsplit(" ", 1)[1] for entry in _serving_names(path)}
    assert used == _AGENT_SOCKET_NAMES


def _offer() -> str:
    return protocol.encode(
        TaskOffer(
            task_id=uuid.uuid4(),
            agent_name="worker-1",
            agent_email="w@agents.example",
            title="Fix the login form",
            description="",
        )
    )


async def test_task_offers_before_a_pong_are_handed_over() -> None:
    offers: list[TaskOffer] = []
    first, second = _offer(), _offer()
    channel = Script(WELCOME, first, second, PONG)

    with pytest.raises(Done):
        await session(channel, wait=_stop_after(1, []), on_offer=offers.append)

    assert [protocol.encode(offer) for offer in offers] == [first, second]


async def test_a_task_offer_without_a_handler_ends_the_session() -> None:
    with pytest.raises(ProtocolError):
        await session(Script(WELCOME, _offer(), PONG), wait=_stop_after(10, []))


async def test_a_task_offer_instead_of_a_welcome_ends_the_session() -> None:
    with pytest.raises(ProtocolError):
        await session(Script(_offer()), on_offer=lambda _: None)


async def test_a_flood_of_task_offers_ends_the_session() -> None:
    most = MAX_OFFERS_PER_HEARTBEAT + protocol.MAX_WAKES_PER_HEARTBEAT
    offers = [_offer() for _ in range(most + 1)]
    with pytest.raises(ProtocolError, match="Too many"):
        await session(Script(WELCOME, *offers, PONG), on_offer=lambda _: None)


async def test_a_wake_reaches_its_handler_and_needs_one() -> None:
    wake = protocol.encode(protocol.Wake(project_agent_id=uuid.uuid4()))
    seen: list[protocol.Wake] = []
    with pytest.raises(Done):
        await session(Script(WELCOME, wake, PONG), wait=_stop_after(1, []), on_wake=seen.append)
    assert len(seen) == 1
    with pytest.raises(ProtocolError, match="Expected a pong"):
        await session(Script(WELCOME, wake, PONG))
