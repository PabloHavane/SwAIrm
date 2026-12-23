"""Daemon connection details that need no database."""

import uuid
from typing import Any

import anyio
import pytest
from fastapi import HTTPException

from swairm_server import daemon_link
from swairm_server.bundles import UploadSlots
from swairm_server.daemons import MAX_PENDING_OFFERS, LiveConnections
from swairm_shared.protocol import CLOSE_POLICY_VIOLATION, TaskOffer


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


def _task_offer() -> TaskOffer:
    return TaskOffer(
        task_id=uuid.uuid4(),
        agent_name="worker-1",
        agent_email="w@agents.example",
        title="Fix the login form",
        description="",
    )


async def _noop() -> None:
    return None


def test_offers_wait_for_a_connected_daemon_only() -> None:
    live = LiveConnections()
    daemon_id = uuid.uuid4()
    assert live.offer(daemon_id, _task_offer()) is False

    forget = live.register(daemon_id, _noop)
    first, second = _task_offer(), _task_offer()
    assert live.offer(daemon_id, first) is True
    assert live.offer(daemon_id, second) is True
    assert live.take_offers(daemon_id) == [first, second]
    assert live.take_offers(daemon_id) == []

    live.offer(daemon_id, _task_offer())
    forget()
    assert live.take_offers(daemon_id) == []
    assert live.offer(daemon_id, _task_offer()) is False


def test_offers_are_capped_per_daemon() -> None:
    live = LiveConnections()
    daemon_id = uuid.uuid4()
    live.register(daemon_id, _noop)
    for _ in range(MAX_PENDING_OFFERS):
        assert live.offer(daemon_id, _task_offer()) is True
    assert live.offer(daemon_id, _task_offer()) is False
    assert len(live.take_offers(daemon_id)) == MAX_PENDING_OFFERS


def test_uploads_in_progress_are_one_per_task_and_two_per_daemon() -> None:
    me = uuid.uuid4()
    slots = UploadSlots()
    daemon, other = uuid.uuid4(), uuid.uuid4()
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    slots.acquire(me, daemon, first)
    with pytest.raises(HTTPException) as same_task:
        slots.acquire(me, daemon, first)
    assert same_task.value.status_code == 409
    slots.acquire(me, daemon, second)
    with pytest.raises(HTTPException) as too_many:
        slots.acquire(me, daemon, third)
    assert too_many.value.status_code == 429
    slots.acquire(me, other, third)  # another daemon has its own slots
    slots.release(me, daemon, first)
    slots.acquire(me, daemon, third)
