"""Limits on request bodies: time and size (docs/hosting/tls.md, "Connection limits").

FastAPI reads the whole body before it checks who is asking, so a slow or endless sender
would hold a connection, or fill the memory. Every HTTP route gets these limits; one that
takes large bodies sets its own once it knows its caller (``own_limits``).
"""

from dataclasses import dataclass
from typing import Any, Final

import anyio
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Bodies outside bundle uploads are at most tens of kilobytes. Provisional technical limits.
BODY_SECONDS: Final = 20
BODY_BYTES: Final = 1024 * 1024
_KEY: Final = "swairm.body_limits"


@dataclass
class _Limits:
    deadline: float
    max_bytes: int | None


def own_limits(scope: Scope | dict[str, Any], seconds: float) -> None:
    """Give this request ``seconds`` from now to send its body, whose size the route bounds
    itself."""
    if _KEY in scope:
        limits: _Limits = scope[_KEY]
        limits.deadline, limits.max_bytes = anyio.current_time() + seconds, None


def _declares_body(scope: Scope) -> bool:
    return any(
        name == b"transfer-encoding" or (name == b"content-length" and value.strip() != b"0")
        for name, value in scope["headers"]
    )


class BodyLimits:
    """ASGI middleware: past a limit, the application sees a disconnection and the client
    gets 408 or 413. A connection whose body was not read to its end is closed after the
    answer."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Shared by reference: inner middlewares may copy the scope.
        limits = _Limits(anyio.current_time() + BODY_SECONDS, BODY_BYTES)
        size, complete, started = 0, False, False
        refusal: tuple[int, str] | None = None

        async def bounded_receive() -> Message:
            nonlocal size, complete, refusal
            if refusal is not None:
                return {"type": "http.disconnect"}
            if complete:
                # What follows the body is only the client's disconnection, whenever it is.
                return await receive()
            with anyio.move_on_after(max(0.0, limits.deadline - anyio.current_time())):
                message = await receive()
                size += len(message.get("body", b""))
                if limits.max_bytes is not None and size > limits.max_bytes:
                    refusal = 413, "The request is too large."
                    return {"type": "http.disconnect"}
                complete = not message.get("more_body", False)
                return message
            refusal = 408, "The request took too long to arrive."
            return {"type": "http.disconnect"}

        async def watched_send(message: Message) -> None:
            nonlocal started
            if refusal is not None and not started:
                return
            if not started and not complete and _declares_body(scope):
                # Answered without reading it all: do not wait for the rest.
                headers = [*message.get("headers", ()), (b"connection", b"close")]
                message = {**message, "headers": headers}
            started = True
            await send(message)

        try:
            await self.app({**scope, _KEY: limits}, bounded_receive, watched_send)
        except Exception:
            if refusal is None or started:
                raise
        if refusal is not None and not started:
            status, detail = refusal
            answer = JSONResponse(
                {"detail": detail}, status_code=status, headers={"Connection": "close"}
            )
            await answer(scope, receive, send)
