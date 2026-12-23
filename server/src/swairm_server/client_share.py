"""A cap on the requests in progress of one client (docs/hosting/tls.md, "Connection limits").

The rate limits count requests per minute, whatever time each takes. This bounds how many one
client address holds at once, so that it cannot take the places of all the others.
"""

from collections import Counter
from typing import Final

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from swairm_server.auth import client_key

# Well above what a browser or a few daemons behind one address need, and a tenth of what the
# proxy lets through (docs/hosting/tls.md). Provisional technical limit.
MAX_IN_PROGRESS: Final = 40
# Answers at once, reads no body and tells nothing: it must keep working when all else waits.
HEALTH_PATH: Final = "/health"


class ClientShare:
    """ASGI middleware: past its share, a client gets 429 until one of its requests ends.

    WebSockets are not counted: they have their own limits once authenticated.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.in_progress = Counter[str]()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == HEALTH_PATH:
            await self.app(scope, receive, send)
            return
        address = scope.get("client")
        client = client_key(address[0] if address else "unknown")
        if self.in_progress[client] >= MAX_IN_PROGRESS:
            answer = JSONResponse(
                {"detail": "Too many requests at once. Try again shortly."},
                status_code=429,
                headers={"Retry-After": "1"},
            )
            await answer(scope, receive, send)
            return
        self.in_progress[client] += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_progress[client] -= 1
            if not self.in_progress[client]:
                del self.in_progress[client]
