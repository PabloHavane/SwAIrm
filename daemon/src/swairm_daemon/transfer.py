"""Git bundles between the daemon and the server, over HTTPS (docs/internals/daemon-protocol.md).

Bundles are too large for the WebSocket, so they travel over two routes of the same
server, authenticated by the daemon token:

- ``GET /api/daemon/tasks/{task_id}/base``: the base bundle a workspace starts from;
- ``PUT /api/daemon/tasks/{task_id}/work``: the agent's work on the task branch.

The same client relays the agent's calls to the server's tools (``call_tool``): one
MCP ``tools/call`` request per HTTP POST (docs/internals/server-tools.md).

Like the WebSocket, the transfer goes out to the configured server only: HTTPS
with certificate checks, no redirect followed, sizes capped.
"""

import contextlib
import http.client
import json
import os
import socket
import ssl
import threading
import uuid
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from swairm_shared.protocol import (
    BUNDLE_MEDIA_TYPE,
    MAX_BASE_BUNDLE_BYTES,
    MAX_BUNDLE_BYTES,
    MCP_AGENT_HEADER,
    MCP_PATH,
    MCP_TASK_HEADER,
)

TIMEOUT_SECONDS: Final = 60
_CHUNK: Final = 64 * 1024
_USER_AGENT: Final = f"swairm-daemon/{version('swairm-daemon')}"
# A tool's answer is small: past this, it is refused.
MAX_TOOL_ANSWER_BYTES: Final = 1024 * 1024

Connect = Callable[[str, int | None], http.client.HTTPConnection]


class TransferError(Exception):
    """A transfer failed; it may succeed later (network, server busy)."""


_PASSING = frozenset({409, 429})


class TransferTimedOut(TransferError):
    """The server gave up waiting for the upload: the link is too slow for it."""


class TransferRefused(TransferError):
    """The server refused the transfer; retrying the same one cannot help."""


class _Text(BaseModel):
    type: str
    text: str


class _ToolResult(BaseModel):
    content: list[_Text]
    is_error: bool = Field(default=False, alias="isError")


class _ToolAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    result: _ToolResult


def _https(host: str, port: int | None) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(
        host, port, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context()
    )


def server_of(connect_url: str) -> tuple[str, int | None]:
    """The server's host and port, from the daemon's ``wss://`` address."""
    parts = urlsplit(connect_url)
    if parts.scheme != "wss" or not parts.hostname:
        raise ValueError("The daemon talks to its server over TLS only.")
    return parts.hostname, parts.port


@dataclass
class Transfer:
    host: str
    port: int | None
    token: str = field(repr=False)
    connect: Connect = _https
    _open: weakref.WeakSet[http.client.HTTPConnection] = field(
        default_factory=weakref.WeakSet, repr=False
    )
    _cut: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def cut(self) -> None:
        """An emergency stop: end the transfers in progress, and start no other."""
        with self._lock:
            self._cut = True
            sockets = [connection.sock for connection in self._open]
        for sock in sockets:
            if sock is not None:
                with contextlib.suppress(OSError):
                    # The plain socket's own method: ``SSLSocket.shutdown`` drops the
                    # encryption first, while another thread may still be writing.
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def _start(self, connection: http.client.HTTPConnection) -> None:
        """Connect, unless a stop came first or meanwhile."""
        connection.connect()
        with self._lock:
            if self._cut:
                raise ConnectionAbortedError("stopped")
            self._open.add(connection)

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": _USER_AGENT}
        headers.update(extra or {})
        if content_type is not None:
            headers["Content-Type"] = content_type
        connection = self.connect(self.host, self.port)
        try:
            self._start(connection)
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            raise TransferError(f"{method} {path} failed: {type(error).__name__}") from error
        if response.status == 408:
            connection.close()
            raise TransferTimedOut(f"{method} {path}: the server answered 408")
        if response.status in _PASSING or response.status >= 500:
            # Server busy, a slot still held by a cut upload, or a slow link: may pass.
            connection.close()
            raise TransferError(f"{method} {path}: the server answered {response.status}")
        if not 200 <= response.status < 300:
            # Redirects included: the token goes to the configured server only.
            connection.close()
            raise TransferRefused(f"{method} {path}: the server answered {response.status}")
        return connection, response

    def download_base(self, task_id: uuid.UUID, destination: Path) -> None:
        """Save the task's base bundle to ``destination``, a new private file."""
        connection, response = self._request("GET", f"/api/daemon/tasks/{task_id}/base")
        try:
            length = response.getheader("Content-Length", "")
            if length.isdigit() and int(length) > MAX_BASE_BUNDLE_BYTES:
                raise TransferRefused("The base bundle is larger than the daemon accepts.")
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            size = 0
            with os.fdopen(fd, "wb") as out:
                while chunk := response.read(_CHUNK):
                    size += len(chunk)
                    if size > MAX_BASE_BUNDLE_BYTES:
                        raise TransferRefused("The base bundle is larger than the daemon accepts.")
                    out.write(chunk)
        except (OSError, http.client.HTTPException) as error:
            raise TransferError(
                f"Downloading the base bundle failed: {type(error).__name__}"
            ) from error
        finally:
            connection.close()

    def upload_work(self, task_id: uuid.UUID, bundle: bytes, final: bool) -> None:
        """Send the agent's work on a task: work in progress, or its submission."""
        if len(bundle) > MAX_BUNDLE_BYTES:
            raise TransferRefused("The bundle is larger than the server accepts.")
        query = "?final=true" if final else ""
        connection, _ = self._request(
            "PUT", f"/api/daemon/tasks/{task_id}/work{query}", bundle, BUNDLE_MEDIA_TYPE
        )
        connection.close()

    def call_tool(
        self,
        subject_id: uuid.UUID,
        tool: str,
        arguments: dict[str, object] | None = None,
        for_agent: bool = False,
    ) -> tuple[str, bool]:
        """Run one of the server's tools for the agent working on the task ``subject_id``
        or, with ``for_agent``, for that director or manager itself: its text answer,
        and whether it is an error. The server's text is relayed as is."""
        header = MCP_AGENT_HEADER if for_agent else MCP_TASK_HEADER
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        }
        connection, response = self._request(
            "POST",
            MCP_PATH,
            json.dumps(request, ensure_ascii=False).encode(),
            "application/json",
            {"Accept": "application/json, text/event-stream", header: str(subject_id)},
        )
        try:
            body = response.read(MAX_TOOL_ANSWER_BYTES + 1)
        except (OSError, http.client.HTTPException) as error:
            raise TransferError(f"Calling {tool} failed: {type(error).__name__}") from error
        finally:
            connection.close()
        if len(body) > MAX_TOOL_ANSWER_BYTES:
            raise TransferRefused(f"The answer to {tool} is larger than the daemon accepts.")
        try:
            result = _ToolAnswer.model_validate_json(body).result
        except ValidationError:
            raise TransferRefused(f"The server's answer to {tool} is malformed.") from None
        text = "\n".join(part.text for part in result.content if part.type == "text")
        return text, result.is_error
