"""Local control of the operator's agent: the gate every MCP tool call goes through.

``LocalControl`` applies the local policy (docs/operators/daemon-policy.md) and the operator's
local commands: pause, resume, withdraw and the emergency stop. Nothing the server
sends can change it. Each refusal, and each command, is reported to the server.

The MCP server (issue #24) wraps every tool with ``guarded``, so that no tool runs
without this gate's consent.
"""

import enum
import functools
import logging
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

import anyio

from swairm_daemon.policy import Policy
from swairm_shared.protocol import TOOL_NAME_PATTERN, Presence, Report, ReportEvent, ReportReason

# Refusal reports wait here while the daemon is offline; beyond this, the oldest are
# dropped. The operator's commands are never dropped.
MAX_PENDING_REPORTS: Final = 200
URGENT_EVENTS: Final = frozenset(
    {"emergency_stop", "task_abandoned", "withdrawn", "paused", "resumed"}
)

# The trace of tool calls: many for an agent that loops, so they never take the place of
# what happened to tasks.
TRACE_EVENTS: Final = frozenset({"tool_called", "tool_failed", "tool_refused"})

_log = logging.getLogger(__name__)


class State(enum.StrEnum):
    RUNNING = "running"
    PAUSED = "paused"  # no new task; tasks in progress go on
    WITHDRAWN = "withdrawn"  # work in progress sent, no task, no tool
    STOPPED = "stopped"  # emergency stop: no tool, tasks abandoned; final


class Refused(Exception):
    """The local policy or a local command refuses this tool call or task."""

    def __init__(self, reason: ReportReason) -> None:
        super().__init__(reason)
        self.reason: ReportReason = reason


class Outbox:
    """Reports waiting to be sent to the server.

    The operator's commands and the tasks they abandon go first and are never dropped,
    then what happened to tasks, then the trace of tool calls. The last two each keep
    their most recent ``MAX_PENDING_REPORTS``: an agent that loops on a tool cannot delay
    or push out an emergency stop, nor a task event.
    """

    def __init__(self) -> None:
        self._urgent: deque[Report] = deque()
        self._tasks: deque[Report] = deque(maxlen=MAX_PENDING_REPORTS)
        self._trace: deque[Report] = deque(maxlen=MAX_PENDING_REPORTS)
        self._lock = threading.Lock()
        # Created in the event loop, by the first ``wait``.
        self._event: anyio.Event | None = None

    def _queue(self, report: Report) -> deque[Report]:
        if report.event in URGENT_EVENTS:
            return self._urgent
        return self._trace if report.event in TRACE_EVENTS else self._tasks

    def put(self, report: Report) -> None:
        with self._lock:
            queue = self._queue(report)
            if len(queue) == queue.maxlen:
                _log.warning("Too many reports waiting for the server: dropping the oldest.")
            queue.append(report)
            event = self._event
        if event is not None:
            event.set()

    def put_back(self, reports: list[Report]) -> None:
        """Return unsent reports to the front, in their order."""
        with self._lock:
            for report in reversed(reports):
                queue = self._queue(report)
                # Full of newer ones since: this one would push the newest out.
                if len(queue) != queue.maxlen:
                    queue.appendleft(report)

    def take(self, limit: int | None = None, other_limit: int | None = None) -> list[Report]:
        """Up to ``limit`` reports: commands first, then at most ``other_limit`` others,
        task events before the tool calls' trace."""
        with self._lock:
            taken: list[Report] = []
            while self._urgent and (limit is None or len(taken) < limit):
                taken.append(self._urgent.popleft())
            others = 0
            for queue in (self._tasks, self._trace):
                while (
                    queue
                    and (limit is None or len(taken) < limit)
                    and (other_limit is None or others < other_limit)
                ):
                    taken.append(queue.popleft())
                    others += 1
        return taken

    def __len__(self) -> int:
        with self._lock:
            return len(self._urgent) + len(self._tasks) + len(self._trace)

    async def wait(self, timeout: float, urgent_only: bool = False) -> None:
        """Return when a report (or, with ``urgent_only``, a command) is
        pending, or after ``timeout`` seconds."""
        with anyio.move_on_after(timeout):
            while True:
                with self._lock:
                    if self._urgent or ((self._tasks or self._trace) and not urgent_only):
                        return
                    self._event = event = anyio.Event()
                await event.wait()


@dataclass
class _Task:
    started: float
    overdue: bool = False


def _noop(task_id: uuid.UUID) -> None:
    return None


def _nothing() -> None:
    return None


@dataclass
class LocalControl:
    """The daemon's local gate. ``policy`` is None when the policy file is unusable."""

    policy: Policy | None
    outbox: Outbox = field(default_factory=Outbox)
    clock: Callable[[], float] = time.monotonic
    # Hooks for the task workspaces (issue #24).
    send_work_in_progress: Callable[[uuid.UUID], None] = _noop
    abandon_workspace: Callable[[uuid.UUID], None] = _noop
    # Ends the transfers in progress on an emergency stop (issue #86).
    cut_transfers: Callable[[], None] = _nothing
    state: State = State.RUNNING
    # During a withdrawal: whether the work in progress was sent.
    _work_sent: bool = False
    _tasks: dict[uuid.UUID, _Task] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    # --- Reports ---------------------------------------------------------------------

    def _report(
        self,
        event: ReportEvent,
        reason: ReportReason | None = None,
        task_id: uuid.UUID | None = None,
        tool: str | None = None,
    ) -> None:
        valid_tool = tool if tool is not None and re.fullmatch(TOOL_NAME_PATTERN, tool) else None
        self.outbox.put(Report(event=event, reason=reason, task_id=task_id, tool=valid_tool))

    def report(
        self,
        event: ReportEvent,
        reason: ReportReason | None = None,
        task_id: uuid.UUID | None = None,
    ) -> None:
        """Report a task event that happened outside the gate (workspace, transfer)."""
        self._report(event, reason, task_id)

    def report_tool(self, event: ReportEvent, tool: str, task_id: uuid.UUID | None) -> None:
        """Trace a tool call the gate let through: ``tool_called`` or ``tool_failed``."""
        self._report(event, None, task_id, tool)

    # --- Checks ----------------------------------------------------------------------

    def _general_refusal(self) -> ReportReason | None:
        if self.state is State.STOPPED:
            return "stopped"
        if self.policy is None:
            return "policy_unavailable"
        if not self.policy.checklist_acknowledged:
            return "checklist_not_acknowledged"
        if self.state is State.WITHDRAWN:
            return "withdrawn"
        return None

    def serving(self) -> bool:
        """Whether tools may run at all: not stopped, withdrawn, or without a policy."""
        with self._lock:
            return self._general_refusal() is None

    def check_tool(
        self, tool: str, task_id: uuid.UUID | None = None, agent_id: uuid.UUID | None = None
    ) -> None:
        """Allow one tool call, or raise ``Refused`` and report it.

        ``agent_id`` is the director or manager the call is made for, if any: the
        operator's policy must name it."""
        with self._lock:
            reason = self._general_refusal()
            if reason is None and self.policy is not None and tool not in self.policy.allowed_tools:
                reason = "tool_not_allowed"
            if (
                reason is None
                and agent_id is not None
                and self.policy is not None
                and str(agent_id) not in self.policy.management_agents
            ):
                reason = "agent_not_allowed"
            if reason is None and task_id is not None:
                self.check_overdue()
                task = self._tasks.get(task_id)
                if task is None:
                    reason = "unknown_task"
                elif task.overdue:
                    reason = "task_overdue"
            if reason is not None:
                self._report("tool_refused", reason, task_id, tool)
                raise Refused(reason)

    def accept_task(self, task_id: uuid.UUID) -> None:
        """Take on a task the server assigns, or raise ``Refused`` and report it."""
        with self._lock:
            reason = self._general_refusal()
            if reason is None and self.state is State.PAUSED:
                reason = "paused"
            if reason is None and self.policy is not None:
                active = sum(1 for task in self._tasks.values() if not task.overdue)
                if active >= self.policy.max_concurrent_tasks or task_id in self._tasks:
                    reason = "quota_reached"
            if reason is not None:
                self._report("task_refused", reason, task_id)
                raise Refused(reason)
            self._tasks[task_id] = _Task(started=self.clock())

    def has_task(self, task_id: uuid.UUID) -> bool:
        with self._lock:
            return task_id in self._tasks

    def is_live(self, task_id: uuid.UUID) -> bool:
        """Held and not overdue: a task the agent may still be handed."""
        with self._lock:
            task = self._tasks.get(task_id)
            return task is not None and not task.overdue

    def finish_task(self, task_id: uuid.UUID) -> None:
        with self._lock:
            self._tasks.pop(task_id, None)

    def check_overdue(self) -> list[uuid.UUID]:
        """Mark tasks past the maximum duration, report each once; returns them."""
        with self._lock:
            if self.policy is None:
                return []
            limit = self.policy.max_task_duration.total_seconds()
            now = self.clock()
            newly = [
                task_id
                for task_id, task in self._tasks.items()
                if not task.overdue and now - task.started >= limit
            ]
            for task_id in newly:
                self._tasks[task_id].overdue = True
                self._report("task_overdue", "task_overdue", task_id)
            return newly

    # --- The operator's local commands -----------------------------------------------

    def pause(self) -> None:
        with self._lock:
            if self.state is State.RUNNING:
                self.state = State.PAUSED
                self._report("paused")

    def resume(self) -> None:
        with self._lock:
            if self.state is State.PAUSED:
                self.state = State.RUNNING
                self._report("resumed")

    def withdraw(self) -> None:
        """Serve nothing more; each task's work in progress is to be sent first, then
        ``withdrawal_done`` reports it."""
        with self._lock:
            if self.state in (State.WITHDRAWN, State.STOPPED):
                return
            for task_id in list(self._tasks):
                try:
                    self.send_work_in_progress(task_id)
                except Exception:
                    _log.exception("Sending the work in progress of task %s failed", task_id)
            self._tasks.clear()
            self.state = State.WITHDRAWN

    def withdrawal_done(self) -> None:
        """Tell the server, which then gives the tasks to other workers: only once their
        work is sent, since the server takes it from their worker alone."""
        with self._lock:
            if self.state is State.WITHDRAWN:
                self._work_sent = True
                self._report("withdrawn")

    def presence(self) -> Presence:
        """The agents' state, as the server is told at each connection: without a usable
        policy, no tool runs and nobody is there. While a withdrawal sends its work, the
        tasks are still held: ``stopped`` would give them away before."""
        with self._lock:
            if self.state is State.WITHDRAWN and not self._work_sent:
                return "paused"
            if self._general_refusal() is not None:
                return "stopped"
            return "paused" if self.state is State.PAUSED else "online"

    def emergency_stop(self) -> None:
        """Cut every tool at once, abandon the task workspaces, report it. Final."""
        with self._lock:
            # First, so that no tool call goes through from here on.
            self.state = State.STOPPED
            try:
                self.cut_transfers()
            except Exception:
                _log.exception("Cutting the transfers in progress failed")
            for task_id in list(self._tasks):
                try:
                    self.abandon_workspace(task_id)
                except Exception:
                    _log.exception("Abandoning the workspace of task %s failed", task_id)
                self._report("task_abandoned", "stopped", task_id)
            self._tasks.clear()
            self._report("emergency_stop")


def guarded[**P, R](
    control: LocalControl, tool: str, task_id: Callable[..., uuid.UUID | None] = lambda **_: None
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Wrap an MCP tool so that it runs only if ``control.check_tool`` allows it."""

    def decorate(handler: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(handler)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            control.check_tool(tool, task_id(**kwargs))
            return await handler(*args, **kwargs)

        return wrapper

    return decorate
