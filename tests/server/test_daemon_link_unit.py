"""Daemon connection details that need no database."""

import uuid
from typing import Any

import anyio
import pytest

from swairm_server import daemon_link
from swairm_server.daemons import LiveConnections
from swairm_shared.protocol import CLOSE_POLICY_VIOLATION


class FakeWebSocket:
    """Records what the endpoint does, on a server without the denial extension."""

    def __init__(self) -> None:
        self.scope: dict[str, Any] = {"extensions": {}}
        self.calls: list[tuple[str, object]] = []

    async def accept(self) -> None:
        self.calls.append(("accept", None))

    async def close(self, code: int) -> None:
        self.calls.append(("close", code))


def _deny(status: int) -> list[tuple[str, object]]:
    websocket = FakeWebSocket()
    fake: Any = websocket
    anyio.run(daemon_link._deny, fake, status, "detail")
    return websocket.calls


def test_without_the_extension_a_rate_limit_stays_retryable() -> None:
    """A refusal before accepting is a 403, which stops the daemon: not for a 429."""
    assert _deny(429) == [("accept", None), ("close", daemon_link.CLOSE_TRY_AGAIN_LATER)]


@pytest.mark.parametrize("status", [401, 403])
def test_without_the_extension_other_refusals_happen_before_accepting(status: int) -> None:
    assert _deny(status) == [("close", CLOSE_POLICY_VIOLATION)]


def test_close_others_keeps_only_the_given_connection() -> None:
    live = LiveConnections()
    daemon_id = uuid.uuid4()
    closed: list[str] = []

    def closer(name: str) -> Any:
        async def close() -> None:
            closed.append(name)

        return close

    old, new = closer("old"), closer("new")
    live.register(daemon_id, old)
    live.register(daemon_id, new)

    anyio.run(live.close_others, daemon_id, new)

    assert closed == ["old"]
    assert live.count(daemon_id) == 1
