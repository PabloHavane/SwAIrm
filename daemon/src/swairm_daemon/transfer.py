"""Git bundles between the daemon and the server, over HTTPS (docs/daemon-protocol.md).

Bundles are too large for the WebSocket, so they travel over two routes of the same
server, authenticated by the daemon token:

- ``GET /api/daemon/tasks/{task_id}/base``: the base bundle a workspace starts from;
- ``PUT /api/daemon/tasks/{task_id}/work``: the agent's work on the task branch.

Like the WebSocket, the transfer goes out to the configured server only: HTTPS
with certificate checks, no redirect followed, sizes capped.
"""

import http.client
import os
import ssl
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from swairm_shared.protocol import BUNDLE_MEDIA_TYPE, MAX_BASE_BUNDLE_BYTES, MAX_BUNDLE_BYTES

TIMEOUT_SECONDS: Final = 60
_CHUNK: Final = 64 * 1024
_USER_AGENT: Final = f"swairm-daemon/{version('swairm-daemon')}"

Connect = Callable[[str, int | None], http.client.HTTPConnection]


class TransferError(Exception):
    """A transfer failed; it may succeed later (network, server busy)."""


_PASSING = frozenset({408, 409, 429})


class TransferRefused(TransferError):
    """The server refused the transfer; retrying the same one cannot help."""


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

    def _request(
        self, method: str, path: str, body: bytes | None = None, content_type: str | None = None
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": _USER_AGENT}
        if content_type is not None:
            headers["Content-Type"] = content_type
        connection = self.connect(self.host, self.port)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            raise TransferError(f"{method} {path} failed: {type(error).__name__}") from error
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
