"""Messages between a daemon and the server, over the daemon's WebSocket connection.

Every message is one JSON text frame with a ``type`` field. Each side validates every
message it receives against these schemas and refuses anything else: unknown types,
unknown fields, wrong types, oversized frames (docs/internals/daemon-protocol.md).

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

# Git bundles travel over HTTPS, outside the WebSocket (docs/internals/daemon-protocol.md).
# Technical caps, applied by both sides: a work bundle the daemon sends, and the
# base bundle it downloads to create a task workspace.
# A task offer fits one message (MAX_MESSAGE_BYTES), even with every character escaped.
MAX_TASK_TITLE_CHARS: Final = 200
MAX_TASK_DESCRIPTION_CHARS: Final = 8_000
# Wakes signalled at one heartbeat, at most; the others follow at the next ones.
MAX_WAKES_PER_HEARTBEAT: Final = 8
MAX_BUNDLE_BYTES: Final = 50 * 1024 * 1024
# The only branch a bundle of a task's work carries.
TASK_REF: Final = "refs/heads/task"
# The longest task duration a local policy may set. The server releases a task held
# for longer than this, plus a margin (docs/coordination/task-lifecycle.md).
MAX_TASK_MINUTES: Final = 24 * 60
MAX_BASE_BUNDLE_BYTES: Final = 512 * 1024 * 1024
BUNDLE_MEDIA_TYPE: Final = "application/x-git-bundle"

# The server's MCP endpoint (docs/internals/server-tools.md): one stateless MCP request per
# HTTP POST, with a JSON answer. The daemon names the task its agent is working on.
MCP_PATH: Final = "/api/daemon/mcp"
MCP_TASK_HEADER: Final = "SwAIrm-Task"
# Names the director or manager a call is made for, instead of a task (ADR 0013).
MCP_AGENT_HEADER: Final = "SwAIrm-Agent"
MAX_MCP_REQUEST_BYTES: Final = 64 * 1024

# The Git identity an agent commits under: checked before it reaches a Git config.
AGENT_NAME_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$"
AGENT_EMAIL_PATTERN: Final = r"^[a-z0-9][a-z0-9._+-]{0,63}@[a-z0-9][a-z0-9.-]{0,252}$"

ErrorCode = Literal["malformed_message", "unexpected_message", "unsupported_protocol"]

# What the daemon's local policy did, reported to the server (docs/operators/daemon-policy.md).
# No control character, line separator, character that changes the direction of the text or
# that shows nothing: they could disguise a title in a terminal or a prompt.
_DISGUISES: Final = (
    r"\x00-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
    r"\u2028-\u202e\u2060-\u206f\u2800\u3164\ufeff\uffa0\ufff9-\ufffb\U000e0000-\U000e0fff"
)
TASK_TITLE_PATTERN: Final = rf"^[^{_DISGUISES}]+$"
# What a sender replaces to make any text fit ``TASK_TITLE_PATTERN``.
NOT_IN_A_TITLE: Final = rf"[{_DISGUISES}]"
ReportEvent = Literal[
    "tool_called",
    "tool_failed",
    "tool_refused",
    "task_accepted",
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
    "agent_not_allowed",
    "quota_reached",
    "task_overdue",
    "unknown_task",
    "paused",
    "withdrawn",
    "stopped",
    "workspace_unavailable",
    "workspace_refused",
    "work_refused",
]
TOOL_NAME_PATTERN: Final = r"^[a-z][a-z0-9_]{0,63}$"


class ProtocolError(ValueError):
    """A frame that is not a valid message of this protocol."""


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# --- Daemon to server ------------------------------------------------------------------


# What a daemon says of its agents when it connects.
Presence = Literal["online", "paused", "stopped"]


class Hello(_Message):
    """First message of the daemon on every connection."""

    type: Literal["hello"] = "hello"
    protocol: int = Field(ge=1)
    daemon_version: str = Field(min_length=1, max_length=64, pattern=r"^[0-9A-Za-z.+_-]+$")
    # Where the operator's local commands left the agents.
    status: Presence = "online"


class Ping(_Message):
    """Heartbeat: the server answers with ``pong``."""

    type: Literal["ping"] = "ping"


class Report(_Message):
    """Something the daemon's local policy did, or a call the agent made through it
    (``tool_called``, ``tool_failed``); the server records it, nothing more."""

    type: Literal["report"] = "report"
    event: ReportEvent
    reason: ReportReason | None = None
    task_id: uuid.UUID | None = None
    tool: str | None = Field(default=None, pattern=TOOL_NAME_PATTERN)


# --- Server to daemon ------------------------------------------------------------------


class TaskOffer(_Message):
    """A task for the daemon's agent. The daemon accepts it (``task_accepted``) or
    refuses it (``task_refused``) under its local policy, and reports which."""

    type: Literal["task_offer"] = "task_offer"
    task_id: uuid.UUID
    agent_name: str = Field(pattern=AGENT_NAME_PATTERN)
    agent_email: str = Field(max_length=318, pattern=AGENT_EMAIL_PATTERN)
    # Written by another agent: untrusted data, shown to the agent as such.
    title: str = Field(min_length=1, max_length=MAX_TASK_TITLE_CHARS, pattern=TASK_TITLE_PATTERN)
    description: str = Field(max_length=MAX_TASK_DESCRIPTION_CHARS)


class Wake(_Message):
    """One of the daemon's directors or managers has events waiting: a signal only, which
    the agent answers by asking for them."""

    type: Literal["wake"] = "wake"
    project_agent_id: uuid.UUID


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
ServerMessage = Annotated[Welcome | Pong | Error | TaskOffer | Wake, Field(discriminator="type")]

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


def parse_server_message(frame: str | bytes) -> Welcome | Pong | Error | TaskOffer | Wake:
    """Validate a frame received by the daemon."""
    try:
        return _server_messages.validate_json(_check_size(frame))
    except ValidationError:
        raise ProtocolError("Not a valid server message.") from None


def encode(message: _Message) -> str:
    return message.model_dump_json()
