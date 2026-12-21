"""The daemon's tasks: offers, workspaces and the work they send (docs/daemon-protocol.md).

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
from swairm_daemon.transfer import Transfer, TransferError, TransferRefused
from swairm_daemon.workspace import WorkspaceError, WorkspaceRefused, Workspaces
from swairm_shared.protocol import ReportReason, TaskOffer

# The server queues at most this many; more are dropped and offered again later.
MAX_PENDING_OFFERS: Final = 32

_log = logging.getLogger(__name__)


@dataclass
class Tasks:
    control: LocalControl
    workspaces: Workspaces
    transfer: Transfer
    _offers: deque[TaskOffer] = field(default_factory=lambda: deque(maxlen=MAX_PENDING_OFFERS))
    _offered: anyio.Event | None = None
    # Accepted tasks, waiting for the agent's ``wait_for_task`` (#83).
    ready: deque[uuid.UUID] = field(default_factory=deque)
    _sent: dict[uuid.UUID, str] = field(default_factory=dict)
    _withdrawn: set[uuid.UUID] = field(default_factory=set)
    _locks: dict[uuid.UUID, threading.Lock] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # --- Offers ----------------------------------------------------------------------

    def on_offer(self, offer: TaskOffer) -> None:
        """Queue an offer received on the connection; handled by ``run_offers``."""
        self._offers.append(offer)
        if self._offered is not None:
            self._offered.set()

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
        self.ready.append(task_id)
        return True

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
                return False
            self._sent[task_id] = digest
            return True

    def _end(self, task_id: uuid.UUID, reason: ReportReason, error: Exception) -> None:
        """End a task for good: abandon its workspace and report why. Never retried."""
        _log.error("Task %s abandoned (%s): %s", task_id, reason, error)
        self.workspaces.abandon(task_id)
        self.control.finish_task(task_id)
        self._withdrawn.discard(task_id)
        self.control.report("task_abandoned", reason, task_id)

    async def run_work_in_progress(
        self, minutes: int, sleep: Callable[[float], Awaitable[None]] = anyio.sleep
    ) -> None:
        """Send each task's work in progress every ``minutes``."""
        while True:
            await sleep(minutes * 60)
            for task_id in self.workspaces.open_tasks():
                if self.control.has_task(task_id):
                    await anyio.to_thread.run_sync(self.send_work, task_id, abandon_on_cancel=True)

    def submit(self, task_id: uuid.UUID) -> bool:
        """Send the final work of a task, then delete its workspace (``submit_work``, #83)."""
        if not self.send_work(task_id, final=True):
            return False
        self.control.finish_task(task_id)
        self.workspaces.remove(task_id)
        return True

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
