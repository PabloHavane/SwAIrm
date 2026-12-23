"""The daemon's tasks: offers, workspaces and work sent (docs/internals/daemon-protocol.md).

- A task offer from the server goes through the local policy first. Once accepted,
  the daemon downloads the task's base bundle, creates the task workspace and
  reports ``task_accepted``; if it cannot, it reports ``task_refused``
  (``workspace_unavailable``) and forgets the task.
- Every ``work_in_progress_minutes``, a daemon-side timer bundles each task
  workspace and sends the work if it changed, without relying on the agent.
  A withdrawal sends it once more before the daemon exits.
- A workspace the daemon refuses to bundle (a tampered Git directory, foreign
  history) or work the server refuses ends its task for good: the daemon abandons
  it and reports ``task_abandoned`` (``workspace_refused`` or ``work_refused``).
  It never retries quietly.
- The agent takes an accepted task with ``wait_for_task`` (docs/internals/agent-tools.md): the
  task is then bound to that agent session, and to no other, until the session ends
  or the task does.
"""

import hashlib
import logging
import tempfile
import threading
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import anyio
import anyio.to_thread

from swairm_daemon.control import LocalControl, Refused
from swairm_daemon.transfer import Transfer, TransferError, TransferRefused, TransferTimedOut
from swairm_daemon.workspace import WorkspaceError, WorkspaceRefused, Workspaces
from swairm_shared.protocol import ReportReason, TaskOffer, Wake

# The server queues at most this many; more are dropped and offered again later.
MAX_PENDING_OFFERS: Final = 32
# How often a waiting ``wait_for_task`` looks for a task, or for a stop.
WAIT_POLL_SECONDS: Final = 0.5
# Work in progress that keeps timing out waits longer between attempts, in ticks.
TIMEOUTS_BEFORE_WAITING: Final = 2
MAX_SKIPPED_TICKS: Final = 4

_log = logging.getLogger(__name__)


class NothingToSubmit(Exception):
    """The task branch has no commit beyond the base: there is no work to submit."""


@dataclass
class Tasks:
    control: LocalControl
    workspaces: Workspaces
    transfer: Transfer
    _offers: deque[TaskOffer] = field(default_factory=lambda: deque(maxlen=MAX_PENDING_OFFERS))
    _offered: anyio.Event | None = None
    # Accepted tasks with their offer, oldest first, and the agent session each is bound to.
    _ready: dict[uuid.UUID, TaskOffer] = field(default_factory=dict)
    _bound: dict[uuid.UUID, object] = field(default_factory=dict)
    _submitting: set[uuid.UUID] = field(default_factory=set)
    _sent: dict[uuid.UUID, str] = field(default_factory=dict)
    # Uploads that timed out in a row, and the ticks to let pass before the next one.
    _timeouts: dict[uuid.UUID, int] = field(default_factory=dict)
    _skips: dict[uuid.UUID, int] = field(default_factory=dict)
    _withdrawn: set[uuid.UUID] = field(default_factory=set)
    _locks: dict[uuid.UUID, threading.Lock] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # Directors and managers with events waiting on the server.
    _wakes: set[uuid.UUID] = field(default_factory=set)

    # --- Offers ----------------------------------------------------------------------

    def on_offer(self, offer: TaskOffer) -> None:
        """Queue an offer received on the connection; handled by ``run_offers``."""
        self._offers.append(offer)
        if self._offered is not None:
            self._offered.set()

    def on_wake(self, wake: Wake) -> None:
        """Remember a wake for the operator's agent, if the policy names it."""
        policy = self.control.policy
        if policy is not None and str(wake.project_agent_id) in policy.management_agents:
            self._wakes.add(wake.project_agent_id)

    async def wait_for_wake(self, agent_id: uuid.UUID, timeout: float) -> bool:
        """Whether a wake came for this agent, within ``timeout``; it is then used up. The
        server repeats it as long as the events were not taken."""
        with anyio.move_on_after(timeout):
            while self.control.serving():
                if agent_id in self._wakes:
                    self._wakes.discard(agent_id)
                    return True
                await anyio.sleep(WAIT_POLL_SECONDS)
        return False

    async def run_offers(self) -> None:
        while True:
            while self._offers:
                offer = self._offers.popleft()
                await anyio.to_thread.run_sync(self.accept, offer, abandon_on_cancel=True)
            self._offered = anyio.Event()
            if not self._offers:
                await self._offered.wait()

    def accept(self, offer: TaskOffer) -> bool:
        """Accept an offer under the local policy and create its workspace."""
        task_id = offer.task_id
        try:
            self.control.accept_task(task_id)
        except Refused:
            return False  # reported by the gate
        try:
            with tempfile.TemporaryDirectory(prefix="swairm-base-") as scratch:
                base = Path(scratch) / "base.bundle"
                self.transfer.download_base(task_id, base)
                self.workspaces.create(task_id, base, offer.agent_name, offer.agent_email)
        except (TransferError, WorkspaceError) as error:
            _log.warning("Task %s refused: its workspace cannot be created (%s).", task_id, error)
            self.control.finish_task(task_id)
            self.control.report("task_refused", "workspace_unavailable", task_id)
            return False
        if not self.control.has_task(task_id):
            # Stopped or withdrawn while the workspace was being made.
            self.workspaces.abandon(task_id)
            return False
        self.control.report("task_accepted", task_id=task_id)
        with self._lock:
            self._ready[task_id] = offer
        return True

    # --- Agent sessions ----------------------------------------------------------------

    def claim(self, session: object) -> tuple[TaskOffer, Path] | None:
        """The task bound to ``session``, else bind it the oldest free one; None if none."""
        with self._lock:
            for task_id in [t for t in self._ready if not self.control.has_task(t)]:
                self._ready.pop(task_id)
                self._bound.pop(task_id, None)
            # Overdue tasks get no more tool calls; a task being submitted is going.
            live = [t for t in self._ready if self.control.is_live(t) and t not in self._submitting]
            mine = [t for t in live if self._bound.get(t) is session]
            free = [t for t in live if t not in self._bound]
            for task_id in mine or free[:1]:
                if task_id not in self.workspaces.open_tasks():
                    continue
                self._bound[task_id] = session
                return self._ready[task_id], self.workspaces.get(task_id).path
            return None

    async def wait_for(
        self, session: object, timeout: float, serving: Callable[[], bool]
    ) -> tuple[TaskOffer, Path] | None:
        """Wait up to ``timeout`` for a task for ``session``; None on timeout or once
        ``serving()`` turns false (stop, withdrawal)."""
        with anyio.move_on_after(timeout):
            while serving():
                claimed = self.claim(session)
                if claimed is not None:
                    return claimed
                await anyio.sleep(WAIT_POLL_SECONDS)
        return None

    def bound_to(self, task_id: uuid.UUID, session: object) -> bool:
        with self._lock:
            return self._bound.get(task_id) is session

    def task_of(self, session: object) -> uuid.UUID | None:
        """The task bound to an agent session, if any."""
        with self._lock:
            return next((t for t, owner in self._bound.items() if owner is session), None)

    def call_server_tool(
        self,
        task_id: uuid.UUID,
        tool: str,
        arguments: dict[str, object] | None = None,
        after: Callable[[], None] | None = None,
    ) -> tuple[str, bool]:
        """Relay a call to one of the server's tools, for the agent working on the task;
        ``after`` runs once the server accepted it."""
        text, is_error = self.transfer.call_tool(task_id, tool, arguments)
        if not is_error and after is not None:
            after()
        return text, is_error

    def call_management_tool(
        self, agent_id: uuid.UUID, tool: str, arguments: dict[str, object]
    ) -> tuple[str, bool]:
        """Relay a call made by a director or a manager for itself (ADR 0013)."""
        return self.transfer.call_tool(agent_id, tool, arguments, for_agent=True)

    def close_failed(self, task_id: uuid.UUID, work_sent: bool) -> None:
        """The server took the agent's failure report: the task is no longer ours.

        The workspace is deleted once its work was sent; otherwise it stays on disk for
        the operator, as after an emergency stop."""
        with self._task_lock(task_id):
            self.control.finish_task(task_id)
            self._forget(task_id)
            if work_sent:
                self.workspaces.remove(task_id)
            else:
                self.workspaces.abandon(task_id)

    def release(self, session: object) -> None:
        """The session ended: its task stays the daemon's, free for the next session."""
        with self._lock:
            for task_id in [t for t, owner in self._bound.items() if owner is session]:
                del self._bound[task_id]

    def _forget(self, task_id: uuid.UUID) -> None:
        with self._lock:
            self._ready.pop(task_id, None)
            self._bound.pop(task_id, None)
        self._timeouts.pop(task_id, None)
        self._skips.pop(task_id, None)

    # --- Work ------------------------------------------------------------------------

    def _task_lock(self, task_id: uuid.UUID) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(task_id, threading.Lock())

    def _served(self, task_id: uuid.UUID) -> bool:
        """Whether the daemon still serves the task: not stopped, refused or ended."""
        served = self.control.has_task(task_id) or task_id in self._withdrawn
        return served and task_id in self.workspaces.open_tasks()

    def send_work(self, task_id: uuid.UUID, final: bool = False) -> bool:
        """Bundle the task workspace and send the work if it changed; True once sent.

        A workspace the daemon refuses to bundle, or work the server refuses, ends
        the task for good. Other failures (network, a Git command that failed to
        run, a full disk) are retried at the next tick.
        """
        with self._task_lock(task_id):
            # Checked again under the lock: an emergency stop may have come first.
            if not self._served(task_id):
                return False
            try:
                bundle = self.workspaces.get(task_id).bundle()
            except WorkspaceRefused as error:
                self._end(task_id, "workspace_refused", error)
                return False
            except (WorkspaceError, OSError) as error:
                _log.warning("Bundling the work of task %s failed (%s).", task_id, error)
                return False
            if bundle is None:
                if final:
                    raise NothingToSubmit
                return True
            digest = hashlib.sha256(bundle).hexdigest()
            if not final and self._sent.get(task_id) == digest:
                return True
            if not self._served(task_id):
                return False
            try:
                self.transfer.upload_work(task_id, bundle, final)
            except TransferRefused as error:
                self._end(task_id, "work_refused", error)
                return False
            except TransferError as error:
                _log.warning("Sending the work of task %s failed (%s).", task_id, error)
                if isinstance(error, TransferTimedOut):
                    self._wait_longer(task_id)
                return False
            self._sent[task_id] = digest
            self._timeouts.pop(task_id, None)
            return True

    def _wait_longer(self, task_id: uuid.UUID) -> None:
        timeouts = self._timeouts[task_id] = self._timeouts.get(task_id, 0) + 1
        if timeouts >= TIMEOUTS_BEFORE_WAITING:
            exponent = min(timeouts - TIMEOUTS_BEFORE_WAITING, 8)
            self._skips[task_id] = min(2**exponent, MAX_SKIPPED_TICKS)

    def _skipped(self, task_id: uuid.UUID) -> bool:
        """Whether to let this tick pass, after uploads that timed out in a row."""
        left = self._skips.pop(task_id, 0)
        if left > 1:
            self._skips[task_id] = left - 1
        return left > 0

    def _end(self, task_id: uuid.UUID, reason: ReportReason, error: Exception) -> None:
        """End a task for good: abandon its workspace and report why. Never retried."""
        _log.error("Task %s abandoned (%s): %s", task_id, reason, error)
        self.workspaces.abandon(task_id)
        self.control.finish_task(task_id)
        self._withdrawn.discard(task_id)
        self._forget(task_id)
        self.control.report("task_abandoned", reason, task_id)

    async def run_work_in_progress(
        self, minutes: int, sleep: Callable[[float], Awaitable[None]] = anyio.sleep
    ) -> None:
        """Send each task's work in progress every ``minutes``."""
        while True:
            await sleep(minutes * 60)
            for task_id in self.workspaces.open_tasks():
                if self.control.has_task(task_id) and not self._skipped(task_id):
                    await anyio.to_thread.run_sync(self.send_work, task_id, abandon_on_cancel=True)

    def submit(self, task_id: uuid.UUID) -> bool:
        """Send the final work of a task, then delete its workspace (``submit_work``, #83).

        Raises ``NothingToSubmit`` when the task branch has no new commit.
        """
        with self._lock:
            self._submitting.add(task_id)
        try:
            if not self.send_work(task_id, final=True):
                return False
            self.control.finish_task(task_id)
            self._forget(task_id)
            self.workspaces.remove(task_id)
            return True
        finally:
            # Last: until then, no session may claim the task.
            with self._lock:
                self._submitting.discard(task_id)

    # --- Withdrawal ------------------------------------------------------------------

    def mark_withdrawn(self, task_id: uuid.UUID) -> None:
        """The control's withdrawal hook: send this task's work before exiting."""
        self._withdrawn.add(task_id)

    async def send_withdrawn(self, timeout: float) -> None:
        """Send the work of the withdrawn tasks, then delete their workspaces.

        A workspace whose work could not be sent stays on disk, and its path is logged.
        """
        with anyio.move_on_after(timeout):
            for task_id in sorted(self._withdrawn):
                sent = await anyio.to_thread.run_sync(
                    self.send_work, task_id, abandon_on_cancel=True
                )
                if sent:
                    self.workspaces.remove(task_id)
                else:
                    self.workspaces.abandon(task_id)
                self._withdrawn.discard(task_id)
        for task_id in self._withdrawn:
            self.workspaces.abandon(task_id)
