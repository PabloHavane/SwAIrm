"""Bundle transfers from the daemon's side (issue #82)."""

import http.client
import json
import socket
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from swairm_daemon import transfer as transfer_module
from swairm_daemon.transfer import (
    Transfer,
    TransferError,
    TransferRefused,
    TransferTimedOut,
    server_of,
)
from swairm_shared.protocol import (
    BUNDLE_MEDIA_TYPE,
    MCP_AGENT_HEADER,
    MCP_PATH,
    MCP_TASK_HEADER,
)

TOKEN = "swd_secret"  # noqa: S105 (not a real token)
BUNDLE = b"# v2 git bundle\nbody"


@dataclass
class Scripted:
    status: int = 200
    body: bytes = BUNDLE
    headers: dict[str, str] = field(default_factory=dict)
    requests: list[tuple[str, str, dict[str, str], bytes]] = field(default_factory=list)


@pytest.fixture
def server() -> Iterator[tuple[Scripted, Transfer]]:
    script = Scripted()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            script.requests.append((self.command, self.path, dict(self.headers), body))
            self.send_response(script.status)
            for name, value in script.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(script.body)))
            self.end_headers()
            self.wfile.write(script.body)

        do_GET = do_PUT = do_POST = _answer

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def connect(host: str, _: int | None) -> http.client.HTTPConnection:
        assert host == "swairm.example.org"
        return http.client.HTTPConnection("127.0.0.1", port, timeout=5)

    yield script, Transfer("swairm.example.org", None, TOKEN, connect)
    httpd.shutdown()
    httpd.server_close()


def test_the_server_address_comes_from_the_wss_url() -> None:
    assert server_of("wss://swairm.example.org:8443/api/daemon/connect") == (
        "swairm.example.org",
        8443,
    )
    with pytest.raises(ValueError, match="TLS"):
        server_of("ws://swairm.example.org/api/daemon/connect")


def test_the_base_bundle_is_saved_to_a_new_private_file(
    server: tuple[Scripted, Transfer], tmp_path: Path
) -> None:
    script, transfer = server
    task_id = uuid.uuid4()
    target = tmp_path / "base.bundle"
    transfer.download_base(task_id, target)
    assert target.read_bytes() == BUNDLE
    assert target.stat().st_mode & 0o777 == 0o600
    method, path, headers, _ = script.requests[0]
    assert (method, path) == ("GET", f"/api/daemon/tasks/{task_id}/base")
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    with pytest.raises(TransferError):
        transfer.download_base(task_id, target)  # never overwritten


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (404, TransferRefused),
        (401, TransferRefused),
        (413, TransferRefused),
        (408, TransferError),
        (409, TransferError),
        (429, TransferError),
        (503, TransferError),
    ],
)
def test_failures_say_whether_a_retry_can_help(
    server: tuple[Scripted, Transfer], tmp_path: Path, status: int, error: type[Exception]
) -> None:
    script, transfer = server
    script.status = status
    with pytest.raises(error) as raised:
        transfer.download_base(uuid.uuid4(), tmp_path / "base.bundle")
    assert isinstance(raised.value, TransferRefused) == (error is TransferRefused)
    assert not (tmp_path / "base.bundle").exists()


def test_redirects_are_never_followed(server: tuple[Scripted, Transfer], tmp_path: Path) -> None:
    script, transfer = server
    script.status = 302
    script.headers = {"Location": "https://elsewhere.example/steal"}
    with pytest.raises(TransferRefused):
        transfer.download_base(uuid.uuid4(), tmp_path / "base.bundle")
    assert len(script.requests) == 1


def test_an_oversized_base_bundle_is_refused(
    server: tuple[Scripted, Transfer], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, transfer = server
    monkeypatch.setattr(transfer_module, "MAX_BASE_BUNDLE_BYTES", 4)
    with pytest.raises(TransferRefused, match="larger"):
        transfer.download_base(uuid.uuid4(), tmp_path / "base.bundle")


def test_work_is_sent_as_a_bundle(server: tuple[Scripted, Transfer]) -> None:
    script, transfer = server
    script.status, script.body = 204, b""
    task_id = uuid.uuid4()
    transfer.upload_work(task_id, BUNDLE, final=False)
    transfer.upload_work(task_id, BUNDLE, final=True)
    (m1, p1, h1, b1), (_, p2, _, _) = script.requests
    assert (m1, p1, b1) == ("PUT", f"/api/daemon/tasks/{task_id}/work", BUNDLE)
    assert h1["Content-Type"] == BUNDLE_MEDIA_TYPE
    assert p2.endswith("?final=true")


def test_oversized_work_is_not_sent(
    server: tuple[Scripted, Transfer], monkeypatch: pytest.MonkeyPatch
) -> None:
    script, transfer = server
    monkeypatch.setattr(transfer_module, "MAX_BUNDLE_BYTES", 4)
    with pytest.raises(TransferRefused):
        transfer.upload_work(uuid.uuid4(), BUNDLE, final=False)
    assert script.requests == []


def test_a_server_tool_call_is_one_mcp_request(server: tuple[Scripted, Transfer]) -> None:
    script, transfer = server
    answer = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}}
    script.body = json.dumps(answer).encode()
    task_id = uuid.uuid4()
    assert transfer.call_tool(task_id, "get_my_task") == ("{}", False)
    ((method, path, headers, body),) = script.requests
    assert (method, path) == ("POST", MCP_PATH)
    assert headers[MCP_TASK_HEADER] == str(task_id)
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(body)["params"] == {"name": "get_my_task", "arguments": {}}
    assert MCP_AGENT_HEADER not in headers


def test_a_managers_call_names_the_agent_and_no_task(server: tuple[Scripted, Transfer]) -> None:
    script, transfer = server
    answer = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}}
    script.body = json.dumps(answer).encode()
    agent_id = uuid.uuid4()
    transfer.call_tool(agent_id, "get_team", for_agent=True)
    ((_, _, headers, _),) = script.requests
    assert headers[MCP_AGENT_HEADER] == str(agent_id)
    assert MCP_TASK_HEADER not in headers


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (404, b"", TransferRefused),
        (429, b"", TransferError),
        (200, b"not json", TransferRefused),
        (200, b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -1}}', TransferRefused),
        (200, b"x" * (transfer_module.MAX_TOOL_ANSWER_BYTES + 1), TransferRefused),
    ],
)
def test_bad_tool_answers_are_refused(
    server: tuple[Scripted, Transfer], status: int, body: bytes, error: type[Exception]
) -> None:
    script, transfer = server
    script.status, script.body = status, body
    with pytest.raises(error):
        transfer.call_tool(uuid.uuid4(), "get_my_task")


def test_a_stop_cuts_an_upload_in_flight_and_every_later_transfer() -> None:
    """The server reads nothing: the upload is stuck until the stop."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        opened = threading.Event()

        def connect(host: str, _: int | None) -> http.client.HTTPConnection:
            return http.client.HTTPConnection("127.0.0.1", port, timeout=30)

        transfer = Transfer("swairm.example.org", None, TOKEN, connect)
        failures: list[Exception] = []

        def upload() -> None:
            try:
                transfer.upload_work(uuid.uuid4(), b"x" * (20 * 1024 * 1024), False)
            except TransferError as error:
                failures.append(error)

        thread = threading.Thread(target=upload)
        thread.start()
        client, _ = listener.accept()
        with client:
            assert client.recv(10)
            opened.set()
            transfer.cut()
            thread.join(10)
            assert not thread.is_alive()
        assert [type(error) for error in failures] == [TransferError]
        with pytest.raises(TransferError):
            transfer.upload_work(uuid.uuid4(), BUNDLE, False)


def test_an_upload_the_server_timed_out_is_told_apart(
    server: tuple[Scripted, Transfer],
) -> None:
    script, transfer = server
    script.status = 408
    with pytest.raises(TransferTimedOut):
        transfer.upload_work(uuid.uuid4(), BUNDLE, False)
