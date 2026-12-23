"""Slow and oversized request bodies are cut, whoever sends them (issue #79)."""

import anyio
import pytest
from starlette.types import Message, Receive, Scope, Send

from swairm_server import body_limits
from swairm_server.app import create_app
from swairm_server.body_limits import BodyLimits, own_limits

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(body_limits, "BODY_SECONDS", 0.1)


def _scope(path: str = "/", method: str = "POST") -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
        "client": ("192.0.2.1", 1234),
        "server": ("testserver", 443),
    }


class Client:
    """Sends the first bytes of a body, then the rest after ``wait`` seconds."""

    def __init__(self, wait: float) -> None:
        self.wait, self.sent, self.answers = wait, 0, list[Message]()

    async def receive(self) -> Message:
        self.sent += 1
        if self.sent == 2:
            await anyio.sleep(self.wait)
        return {"type": "http.request", "body": b"{", "more_body": self.sent < 2}

    async def send(self, message: Message) -> None:
        self.answers.append(message)


async def _read(receive: Receive) -> bool:
    """Whether the whole body came."""
    while (message := await receive())["type"] == "http.request":
        if not message["more_body"]:
            return True
    return False


async def _answer(send: Send, status: int) -> None:
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def test_a_slow_body_is_cut_before_anyone_logs_in() -> None:
    """The real application, without a database: it is not even asked who calls."""
    client = Client(wait=30)
    with anyio.fail_after(5):
        await create_app()(_scope("/api/auth/login"), client.receive, client.send)
    assert client.answers[0]["status"] == 408
    assert (b"connection", b"close") in client.answers[0]["headers"]


async def test_a_large_body_is_cut_before_anyone_logs_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(body_limits, "BODY_BYTES", 1)
    client = Client(wait=0)
    await create_app()(_scope("/api/auth/login"), client.receive, client.send)
    assert client.answers[0]["status"] == 413


@pytest.mark.parametrize("fails", [False, True])
async def test_the_answer_is_408_whatever_the_application_makes_of_it(fails: bool) -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        assert await _read(receive) is False
        if fails:
            raise RuntimeError("disconnected")
        await _answer(send, 400)

    client = Client(wait=30)
    await BodyLimits(app)(_scope(), client.receive, client.send)
    assert [m["status"] for m in client.answers if "status" in m] == [408]


async def test_a_route_may_set_its_own_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(body_limits, "BODY_BYTES", 1)

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        own_limits(scope, 10)
        await _answer(send, 204 if await _read(receive) else 400)

    client = Client(wait=0.3)
    await BodyLimits(app)(_scope(), client.receive, client.send)
    assert client.answers[0]["status"] == 204


async def test_the_deadline_ends_with_the_body() -> None:
    """A long answer, such as a wait for events, is not cut."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        assert await _read(receive) is True
        await anyio.sleep(0.3)
        assert (await receive())["type"] == "http.request"
        await _answer(send, 200)

    client = Client(wait=0)
    await BodyLimits(app)(_scope(), client.receive, client.send)
    assert client.answers[0]["status"] == 200


@pytest.mark.parametrize(
    ("header", "closed"),
    [
        ((b"content-length", b"900"), True),
        ((b"transfer-encoding", b"chunked"), True),
        (None, False),
    ],
)
async def test_an_answer_does_not_wait_for_an_unread_body(
    header: tuple[bytes, bytes] | None, closed: bool
) -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await _answer(send, 403)

    scope, client = _scope(), Client(wait=30)
    scope["headers"] += [header] if header else []
    await BodyLimits(app)(scope, client.receive, client.send)
    assert client.answers[0]["status"] == 403
    assert ((b"connection", b"close") in client.answers[0]["headers"]) is closed


async def test_a_body_read_to_its_end_keeps_the_connection() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await _read(receive)
        await _answer(send, 200)

    scope, client = _scope(), Client(wait=0)
    scope["headers"] += [(b"content-length", b"2")]
    await BodyLimits(app)(scope, client.receive, client.send)
    assert client.answers[0]["headers"] == []


async def test_an_applications_own_failure_is_not_hidden() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError("bug")

    client = Client(wait=0)
    with pytest.raises(RuntimeError, match="bug"):
        await BodyLimits(app)(_scope(), client.receive, client.send)
