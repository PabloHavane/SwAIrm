"""One client cannot hold the places of the others (issue #108)."""

import anyio
import pytest
from starlette.types import Message, Receive, Scope, Send

from swairm_server import client_share
from swairm_server.app import create_app
from swairm_server.client_share import ClientShare

pytestmark = pytest.mark.anyio

CAP = 2


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_share, "MAX_IN_PROGRESS", CAP)


def _scope(client: str = "192.0.2.1", path: str = "/", kind: str = "http") -> Scope:
    return {
        "type": kind,
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET" if path == "/health" else "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"content-length", b"9")],
        "client": (client, 1234),
        "server": ("testserver", 443),
    }


async def _never() -> Message:
    await anyio.sleep_forever()
    raise AssertionError


class Held:
    """An application whose requests last until ``release``."""

    def __init__(self, fails: bool = False) -> None:
        self.release, self.running, self.fails = anyio.Event(), 0, fails

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.running += 1
        try:
            await self.release.wait()
            if self.fails:
                raise RuntimeError
        finally:
            self.running -= 1


async def _ask(app: ClientShare, scope: Scope) -> list[Message]:
    answers = list[Message]()

    async def send(message: Message) -> None:
        answers.append(message)

    await app(scope, _never, send)
    return answers


async def test_a_client_past_its_share_is_refused_and_the_others_are_not() -> None:
    held = Held()
    app = ClientShare(held)
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            # Two addresses of one IPv6 block are one client.
            for client in ("2001:db8::1", "2001:db8::2"):
                group.start_soon(_ask, app, _scope(client))
            await anyio.wait_all_tasks_blocked()
            refused = await _ask(app, _scope("2001:db8::3"))
            assert refused[0]["status"] == 429
            assert (b"retry-after", b"1") in refused[0]["headers"]
            for scope in (
                _scope("192.0.2.1"),
                _scope("2001:db8::3", path="/health"),
                _scope("2001:db8::3", kind="websocket"),
            ):
                group.start_soon(_ask, app, scope)
            await anyio.wait_all_tasks_blocked()
            assert held.running == CAP + 3
            held.release.set()
    assert not app.in_progress


async def test_a_place_is_given_back_when_the_request_fails_or_is_cancelled() -> None:
    held = Held(fails=True)
    app = ClientShare(held)
    with anyio.move_on_after(0.05):
        await _ask(app, _scope())
    assert not app.in_progress
    held.release.set()
    with pytest.raises(RuntimeError):
        await _ask(app, _scope())
    assert not app.in_progress


async def test_the_application_caps_slow_senders_before_anyone_logs_in() -> None:
    """The real application, without a database. The refusal closes the connection, whose body
    was not read."""
    app = create_app()
    answers = list[Message]()

    async def send(message: Message) -> None:
        answers.append(message)

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            for _ in range(CAP):
                group.start_soon(app, _scope(path="/api/auth/login"), _never, send)
            await anyio.wait_all_tasks_blocked()
            assert not answers
            await app(_scope(path="/api/auth/login"), _never, send)
            assert answers[0]["status"] == 429
            assert (b"connection", b"close") in answers[0]["headers"]
            answers.clear()
            await app(_scope(path="/health"), _never, send)
            assert answers[0]["status"] == 200
            group.cancel_scope.cancel()
