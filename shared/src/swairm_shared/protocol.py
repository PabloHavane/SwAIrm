"""Messages between a daemon and the server, over the daemon's WebSocket connection.

Every message is one JSON text frame with a ``type`` field. Each side validates every
message it receives against these schemas and refuses anything else: unknown types,
unknown fields, wrong types, oversized frames (docs/daemon-protocol.md).

The protocol is versioned by ``PROTOCOL_VERSION``. The daemon announces its version
in ``hello``; the server refuses a version it does not speak.
"""

import uuid
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

PROTOCOL_VERSION: Final = 1
# Larger frames are refused before parsing; uvicorn is started with the same limit.
MAX_MESSAGE_BYTES: Final = 64 * 1024
# The daemon sends a ping this often; the server drops a connection silent for
# HEARTBEAT_TIMEOUT_SECONDS, and the daemon one that leaves a ping unanswered as long.
HEARTBEAT_SECONDS: Final = 20
HEARTBEAT_TIMEOUT_SECONDS: Final = 3 * HEARTBEAT_SECONDS
# The daemon must say hello this soon after connecting.
HELLO_TIMEOUT_SECONDS: Final = 10
# WebSocket close code for a refused connection or message (RFC 6455: policy violation).
CLOSE_POLICY_VIOLATION: Final = 1008

ErrorCode = Literal["malformed_message", "unexpected_message", "unsupported_protocol"]

# What the daemon's local policy did, reported to the server (docs/daemon-policy.md).
ReportEvent = Literal[
    "tool_refused",
    "task_refused",
    "task_overdue",
    "task_abandoned",
    "emergency_stop",
    "paused",
    "resumed",
    "withdrawn",
]
# Why, as a fixed code: the server never stores free text from a daemon here.
ReportReason = Literal[
    "policy_unavailable",
    "checklist_not_acknowledged",
    "tool_not_allowed",
    "quota_reached",
    "task_overdue",
    "unknown_task",
    "paused",
    "withdrawn",
    "stopped",
]
TOOL_NAME_PATTERN: Final = r"^[a-z][a-z0-9_]{0,63}$"


class ProtocolError(ValueError):
    """A frame that is not a valid message of this protocol."""


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# --- Daemon to server ------------------------------------------------------------------


class Hello(_Message):
    """First message of the daemon on every connection."""

    type: Literal["hello"] = "hello"
    protocol: int = Field(ge=1)
    daemon_version: str = Field(min_length=1, max_length=64, pattern=r"^[0-9A-Za-z.+_-]+$")


class Ping(_Message):
    """Heartbeat: the server answers with ``pong``."""

    type: Literal["ping"] = "ping"


class Report(_Message):
    """Something the daemon's local policy did; the server records it, nothing more."""

    type: Literal["report"] = "report"
    event: ReportEvent
    reason: ReportReason | None = None
    task_id: uuid.UUID | None = None
    tool: str | None = Field(default=None, pattern=TOOL_NAME_PATTERN)


# --- Server to daemon ------------------------------------------------------------------


class Welcome(_Message):
    """The server's answer to ``hello``: the connection is ready."""

    type: Literal["welcome"] = "welcome"
    protocol: int = Field(ge=1)
    daemon_id: uuid.UUID
    heartbeat_seconds: int = Field(ge=1, le=3600)


class Pong(_Message):
    type: Literal["pong"] = "pong"


class Error(_Message):
    """Sent before the server closes a connection because of a message."""

    type: Literal["error"] = "error"
    code: ErrorCode


DaemonMessage = Annotated[Hello | Ping | Report, Field(discriminator="type")]
ServerMessage = Annotated[Welcome | Pong | Error, Field(discriminator="type")]

_daemon_messages: TypeAdapter[DaemonMessage] = TypeAdapter(DaemonMessage)
_server_messages: TypeAdapter[ServerMessage] = TypeAdapter(ServerMessage)


def _check_size(frame: str | bytes) -> str:
    if not isinstance(frame, str):
        raise ProtocolError("Messages are JSON text frames.")
    if len(frame.encode()) > MAX_MESSAGE_BYTES:
        raise ProtocolError("Message too large.")
    return frame


def parse_daemon_message(frame: str | bytes) -> Hello | Ping | Report:
    """Validate a frame received by the server."""
    try:
        return _daemon_messages.validate_json(_check_size(frame))
    except ValidationError:
        raise ProtocolError("Not a valid daemon message.") from None


def parse_server_message(frame: str | bytes) -> Welcome | Pong | Error:
    """Validate a frame received by the daemon."""
    try:
        return _server_messages.validate_json(_check_size(frame))
    except ValidationError:
        raise ProtocolError("Not a valid server message.") from None


def encode(message: _Message) -> str:
    return message.model_dump_json()
