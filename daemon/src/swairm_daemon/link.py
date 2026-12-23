"""The daemon's outbound connection to the server: handshake, heartbeat, reconnection.

The daemon only ever connects out, over ``wss://``; it opens no listening port.
Each connection says ``hello``, waits for ``welcome``, then sends a ``ping`` every
heartbeat and expects a ``pong``. A lost or broken connection is retried with
exponential backoff and jitter; a refused token or an unsupported protocol stops
the daemon, since retrying cannot fix them (docs/daemon-protocol.md).
"""

import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from importlib.metadata import version
from typing import Final, Protocol

import anyio
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, SecurityError, WebSocketException

from swairm_daemon.config import Settings
from swairm_daemon.control import URGENT_EVENTS, Outbox
from swairm_shared import protocol
from swairm_shared.protocol import (
    Error,
    Hello,
    Ping,
    Pong,
    Presence,
    ProtocolError,
    TaskOffer,
    Wake,
    Welcome,
)

VERSION: Final = version("swairm-daemon")
BACKOFF_BASE_SECONDS: Final = 1.0
BACKOFF_MAX_SECONDS: Final = 60.0
# A connection that lasted this long resets the backoff.
STABLE_SECONDS: Final = 60.0
# Below the server's limit of 20 reports a minute per connection.
REPORTS_PER_MINUTE: Final = 18
# Task events and tool calls get only part of it: the rest stays free for the operator's
# commands, so that no flood or backlog delays an emergency stop.
OTHER_REPORTS_PER_MINUTE: Final = 10
# A hostile or broken server must not make the daemon ping in a tight loop.
MIN_HEARTBEAT_SECONDS: Final = 5
# The server queues at most this many offers per heartbeat; more is a protocol error.
MAX_OFFERS_PER_HEARTBEAT: Final = 32

_log = logging.getLogger(__name__)


class Channel(Protocol):
    """The part of a WebSocket connection the daemon uses."""

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...


Connector = Callable[[str, str], AbstractAsyncContextManager[Channel]]


class Stopped(Exception):
    """An error that retrying cannot fix: the daemon stops."""


class _connect_without_redirects(connect):
    """The daemon sends its token to the configured server only: redirects are refused."""

    def process_redirect(self, exc: Exception) -> Exception | str:
        if isinstance(exc, InvalidStatus) and 300 <= exc.response.status_code < 400:
            return SecurityError("The server answered with a redirect, which the daemon refuses.")
        return exc


def open_channel(url: str, token: str) -> AbstractAsyncContextManager[Channel]:
    """A WebSocket connection to the server, authenticated by the daemon token."""
    return _connect_without_redirects(
        url,
        additional_headers={"Authorization": f"Bearer {token}"},
        user_agent_header=f"swairm-daemon/{VERSION}",
        max_size=protocol.MAX_MESSAGE_BYTES,
        open_timeout=10,
    )


def backoff(attempt: int, rng: Callable[[], float] = random.random) -> float:
    """Delay before retry number ``attempt``: exponential, capped, with full jitter."""
    ceiling = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** min(attempt, 16))
    return max(BACKOFF_BASE_SECONDS, ceiling * rng())


async def _receive(channel: Channel, timeout: float) -> Welcome | Pong | TaskOffer | Wake:
    with anyio.fail_after(timeout):
        frame = await channel.recv()
    message = protocol.parse_server_message(frame)
    if isinstance(message, Error):
        if message.code == "unsupported_protocol":
            raise Stopped("The server does not speak this daemon's protocol: update it.")
        raise ProtocolError(f"The server refused a message: {message.code}.")
    return message


async def session(
    channel: Channel,
    on_welcome: Callable[[Welcome], None] = lambda _: None,
    wait: Callable[[float], Awaitable[None]] | None = None,
    outbox: Outbox | None = None,
    clock: Callable[[], float] = time.monotonic,
    wait_urgent: Callable[[float], Awaitable[None]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    on_offer: Callable[[TaskOffer], None] | None = None,
    on_wake: Callable[[Wake], None] | None = None,
    presence: Callable[[], Presence] = lambda: "online",
) -> None:
    """Run one connection until it breaks; raises on any protocol violation.

    The server sends task offers just before a ``pong``; each goes to ``on_offer``,
    which only queues it. Without ``on_offer``, an offer is a protocol error. The same
    goes for wakes and ``on_wake``.

    Pending local policy reports are sent before each ping: the operator's commands
    first, at most ``REPORTS_PER_MINUTE`` in all, ``OTHER_REPORTS_PER_MINUTE`` of them not
    commands, below the server's limit. Between heartbeats the session waits with ``wait``, by
    default until a report arrives (``Outbox.wait``), so that an emergency stop
    reaches the server at once. Once the budget of the other reports is spent, it still
    wakes for a command or a task event (``wait_urgent``).
    """
    if wait is None:
        wait = outbox.wait if outbox is not None else anyio.sleep
    if wait_urgent is None and outbox is not None:
        box = outbox

        async def wait_urgent(timeout: float) -> None:
            await box.wait(timeout, urgent_only=True)

    await channel.send(
        protocol.encode(
            Hello(protocol=protocol.PROTOCOL_VERSION, daemon_version=VERSION, status=presence())
        )
    )
    welcome = await _receive(channel, protocol.HELLO_TIMEOUT_SECONDS)
    if not isinstance(welcome, Welcome) or welcome.protocol != protocol.PROTOCOL_VERSION:
        raise ProtocolError("Expected a welcome for this protocol version.")
    on_welcome(welcome)
    heartbeat = max(MIN_HEARTBEAT_SECONDS, welcome.heartbeat_seconds)
    window_start, sent, others = clock(), 0, 0
    while True:
        if clock() - window_start >= 60:
            window_start, sent, others = clock(), 0, 0
        if outbox is not None:
            total, other = await _send_reports(
                channel, outbox, REPORTS_PER_MINUTE - sent, OTHER_REPORTS_PER_MINUTE - others
            )
            sent, others = sent + total, others + other
        await channel.send(protocol.encode(Ping()))
        await _await_pong(channel, on_offer, on_wake)
        window_left = max(0.0, window_start + 60 - clock())
        if outbox is not None and sent >= REPORTS_PER_MINUTE:
            # Out of budget: wait for the next window, whatever is pending.
            await sleep(min(heartbeat, window_left))
        elif wait_urgent is not None and others >= OTHER_REPORTS_PER_MINUTE:
            # The others wait for the next window; a command still goes out at once.
            await wait_urgent(min(heartbeat, window_left))
        else:
            await wait(heartbeat)


async def _await_pong(
    channel: Channel,
    on_offer: Callable[[TaskOffer], None] | None,
    on_wake: Callable[[Wake], None] | None = None,
) -> None:
    """Read the answer to a ping: task offers and wakes, if any, then the pong."""
    with anyio.fail_after(protocol.HEARTBEAT_TIMEOUT_SECONDS):
        for _ in range(MAX_OFFERS_PER_HEARTBEAT + protocol.MAX_WAKES_PER_HEARTBEAT + 1):
            message = await _receive(channel, protocol.HEARTBEAT_TIMEOUT_SECONDS)
            if isinstance(message, Pong):
                return
            if isinstance(message, Wake) and on_wake is not None:
                on_wake(message)
                continue
            if not isinstance(message, TaskOffer) or on_offer is None:
                raise ProtocolError("Expected a pong.")
            on_offer(message)
    raise ProtocolError("Too many task offers and wakes at once.")


async def _send_reports(
    channel: Channel, outbox: Outbox, budget: int, other_budget: int
) -> tuple[int, int]:
    """Send pending reports within the budgets; returns how many, and how many of
    them are not commands."""
    reports = outbox.take(max(0, budget), max(0, other_budget))
    for index, report in enumerate(reports):
        try:
            await channel.send(protocol.encode(report))
        except BaseException:
            # Not lost: sent on the next connection.
            outbox.put_back(reports[index:])
            raise
    return len(reports), sum(1 for report in reports if report.event not in URGENT_EVENTS)


async def run(
    settings: Settings,
    connector: Connector = open_channel,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    rng: Callable[[], float] = random.random,
    outbox: Outbox | None = None,
    on_offer: Callable[[TaskOffer], None] | None = None,
    on_wake: Callable[[Wake], None] | None = None,
    presence: Callable[[], Presence] = lambda: "online",
) -> None:
    """Stay connected to the server; returns only by raising ``Stopped``."""
    attempt = 0

    def welcomed(welcome: Welcome) -> None:
        _log.info("Connected to the server as daemon %s.", welcome.daemon_id)

    while True:
        started = time.monotonic()
        try:
            async with connector(settings.url, settings.token) as channel:
                await session(
                    channel,
                    welcomed,
                    outbox=outbox,
                    on_offer=on_offer,
                    on_wake=on_wake,
                    presence=presence,
                )
        except InvalidStatus as error:
            status = error.response.status_code
            if status in (401, 403):
                raise Stopped(
                    f"The server refused the connection (HTTP {status}): the token is"
                    " unknown or revoked. Register the daemon again."
                ) from None
            _log.warning("The server refused the connection (HTTP %d); retrying.", status)
        except (OSError, TimeoutError, WebSocketException, ProtocolError) as error:
            _log.warning("Connection lost (%s); retrying.", type(error).__name__)
        if time.monotonic() - started >= STABLE_SECONDS:
            attempt = 0
        delay = backoff(attempt, rng)
        attempt += 1
        _log.info("Reconnecting in %.1f s.", delay)
        await sleep(delay)
