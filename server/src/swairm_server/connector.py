"""The forge connector: a background thread between the deliveries and the forge.

Every few seconds it refreshes the copies of the connected repositories, checks the work
received, sends what may be sent to its work branch, opens the pull requests, and merges
what was accepted once the forge's checks pass (docs/hosting/forge.md). Git and the network run
outside any transaction. Each result is written under the audit chain's lock, and only if
the delivery is still the one the work was done for.

``swairm-forge`` is the instance administrator's command: only they connect a repository to
a project, with the database owner's account.
"""

import argparse
import logging
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from sqlalchemy import create_engine, delete, exists, func, pool, select
from sqlalchemy.orm import Session, sessionmaker

from swairm_server.audit import lock_chain, record_event
from swairm_server.bundles import BundleStore
from swairm_server.db.models import (
    Agent,
    Delivery,
    ForgeRepository,
    Project,
    ProjectAgent,
    Task,
)
from swairm_server.db.values import MERGE_METHODS
from swairm_server.deliveries import HUMAN_APPLIES
from swairm_server.forge import Forge, ForgeError
from swairm_server.github import REPOSITORY, GitHub
from swairm_server.repository import (
    GitError,
    Identity,
    NotAhead,
    Repository,
    Rules,
    WorkRefused,
)
from swairm_server.task_lifecycle import SYSTEM, agent_identity, return_to_team, transition
from swairm_server.wakes import notify

_log = logging.getLogger(__name__)

# Provisional technical limits.
TICK_SECONDS: Final = 5
REFRESH_SECONDS: Final = 120
CHECKS_POLL: Final = timedelta(seconds=30)
# The forge may take a moment to start the checks of a commit it just received.
SETTLE: Final = timedelta(seconds=60)
CHECKS_DEADLINE: Final = timedelta(hours=24)
MAX_BACKOFF_SECONDS: Final = 900
MAX_JOBS: Final = 100
# In one pass, so that a project's queue does not hide the others'.
MAX_JOBS_PER_PROJECT: Final = 5
LONG_JOB_SECONDS: Final = 5
UNDER_REVIEW: Final = ("in_review", "awaiting_approval", "merging")
# Rules whose work never leaves the server on its own.
KEPT: Final = frozenset({HUMAN_APPLIES, "S7"})


@dataclass(frozen=True)
class Job:
    """One delivery as it was read: what the thread works on without a transaction."""

    task_id: uuid.UUID
    project_id: uuid.UUID
    commit: str
    final: bool
    status: str
    matched_rules: frozenset[str]
    round: int
    pushed: str | None
    pushed_at: datetime | None
    pull: int | None
    accepted_at: datetime | None
    title: str
    agent_name: str
    operator_name: str
    identity: Identity
    rules: Rules
    link: ForgeRepository

    def branch(self, number: int) -> str:
        """The task's work branch. An attempt that starts over gets a new one: nothing is
        ever forced."""
        return f"swairm/task-{self.task_id}" + (f"-{number}" if number > 1 else "")


@dataclass
class Connector:
    sessions: sessionmaker[Session]
    store: BundleStore
    root: Path
    forges: Mapping[str, Forge]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    _refreshed: dict[uuid.UUID, float] = field(default_factory=dict)
    _resting: dict[uuid.UUID, float] = field(default_factory=dict)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self.root.mkdir(mode=0o700, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="forge-connector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                _log.exception("The forge connector failed; it tries again")
            self._stop.wait(TICK_SECONDS)

    def run_once(self) -> None:
        for link in self._links():
            if time.monotonic() >= self._refreshed.get(link.project_id, 0):
                self._refresh(link)
        for job in self._jobs():
            if self._stop.is_set():
                return
            started = time.monotonic()
            if started < self._resting.get(job.project_id, 0):
                continue
            self._advance(job)
            spent = time.monotonic() - started
            if spent > LONG_JOB_SECONDS:
                # The others come first: one project's heavy work takes half the time at most.
                self._resting[job.project_id] = time.monotonic() + spent

    # --- Copies ------------------------------------------------------------------------

    def _links(self) -> list[ForgeRepository]:
        with self.sessions() as db:
            links = db.scalars(
                select(ForgeRepository)
                .join(Project, Project.id == ForgeRepository.project_id)
                .where(Project.status != "archived", ForgeRepository.forge.in_(sorted(self.forges)))
                .order_by(ForgeRepository.project_id)
            ).all()
            db.expunge_all()
            return list(links)

    def _repository(self, link: ForgeRepository) -> Repository:
        remote = self.forges[link.forge].remote(link.repository)
        return Repository(self.root, link.project_id, remote)

    def _refresh(self, link: ForgeRepository) -> None:
        """Follow the integration branch, and renew the bundle workspaces start from."""
        self._refreshed[link.project_id] = time.monotonic() + REFRESH_SECONDS
        try:
            repository = self._repository(link)
            repository.refresh()
            repository.write_base(self.store.base(link.project_id))
        except (GitError, ForgeError, OSError) as error:
            _log.warning("Project %s: its repository was not refreshed: %s", link.project_id, error)

    # --- Deliveries --------------------------------------------------------------------

    def _jobs(self) -> list[Job]:
        place = func.row_number().over(
            partition_by=Delivery.project_id, order_by=(Delivery.next_try_at, Delivery.task_id)
        )
        due = (
            select(Delivery.task_id, place.label("place"))
            .where(
                Delivery.status.in_(("received", "sending", "merging")),
                Delivery.next_try_at <= self.clock(),
            )
            .subquery()
        )
        with self.sessions() as db:
            rows = db.execute(
                select(Delivery, Task, ForgeRepository, Project, Agent)
                .join(due, due.c.task_id == Delivery.task_id)
                .join(Task, Task.id == Delivery.task_id)
                .join(ForgeRepository, ForgeRepository.project_id == Delivery.project_id)
                .join(Project, Project.id == Delivery.project_id)
                .join(ProjectAgent, ProjectAgent.id == Task.assignee_id)
                .join(Agent, Agent.id == ProjectAgent.agent_id)
                .where(
                    due.c.place <= MAX_JOBS_PER_PROJECT,
                    Project.status != "archived",
                    ForgeRepository.forge.in_(sorted(self.forges)),
                )
                .order_by(due.c.place, Delivery.next_try_at, Delivery.task_id)
                .limit(MAX_JOBS)
            ).all()
            jobs = [
                Job(
                    task_id=task.id,
                    project_id=project.id,
                    commit=delivery.commit_sha,
                    final=delivery.final,
                    status=delivery.status,
                    matched_rules=frozenset(delivery.matched_rules),
                    round=delivery.branch_round,
                    pushed=delivery.pushed_sha,
                    pushed_at=delivery.pushed_at,
                    pull=delivery.pull_number,
                    accepted_at=delivery.accepted_at,
                    title=task.title,
                    agent_name=agent.name,
                    operator_name=agent.operator_name,
                    identity=Identity(*agent_identity(agent)),
                    rules=Rules(
                        tuple(project.sensitive_patterns),
                        project.large_diff_lines,
                        project.large_diff_deleted_files,
                    ),
                    link=link,
                )
                for delivery, task, link, project, agent in rows
            ]
            db.expunge_all()
            return jobs

    def _advance(self, job: Job) -> None:
        step = {"received": self._check, "sending": self._send, "merging": self._merge}
        try:
            step[job.status](job)
        except (GitError, ForgeError, OSError) as error:
            self._try_later(job, str(error))
        except Exception:
            _log.exception("Task %s: the forge connector failed", job.task_id)
            self._try_later(job, "Unexpected error: see the server's log.")

    def _write(self, job: Job, change: Callable[[Session, Delivery, Task], None]) -> bool:
        """Apply a result, if the delivery is still the one it is about."""
        with self.sessions() as db, db.begin():
            lock_chain(db)
            delivery = db.get(Delivery, job.task_id, with_for_update=True)
            if (
                delivery is None
                or delivery.commit_sha != job.commit
                or delivery.status != job.status
                or delivery.final != job.final
            ):
                return False
            change(db, delivery, db.get_one(Task, job.task_id, with_for_update=True))
            return True

    def _try_later(self, job: Job, detail: str) -> None:
        _log.warning("Task %s: %s", job.task_id, detail)

        def change(db: Session, delivery: Delivery, task: Task) -> None:
            delivery.error_count += 1
            delay = min(10 * 2 ** min(delivery.error_count, 10), MAX_BACKOFF_SECONDS)
            delivery.next_try_at = self.clock() + timedelta(seconds=delay)
            delivery.detail = detail[:500]

        self._write(job, change)

    def _audit(self, db: Session, job: Job, action: str, **details: object) -> None:
        record_event(
            db,
            actor_type="system",
            actor_id=None,
            actor_name="server",
            action=action,
            target=f"task:{job.task_id}",
            details={
                "commit": job.commit,
                "agent": job.agent_name,
                "operator": job.operator_name,
                **details,
            },
            project_id=job.project_id,
        )

    # --- Checking ----------------------------------------------------------------------

    def _check(self, job: Job) -> None:
        bundle = self.store.work(job.task_id)
        try:
            checked = self._repository(job.link).check(bundle, job.commit, job.identity, job.rules)
        except WorkRefused as refusal:
            reason = str(refusal)
            self._write(
                job, lambda db, delivery, task: self._refuse(db, job, delivery, task, reason)
            )
            return

        def change(db: Session, delivery: Delivery, task: Task) -> None:
            rules = [*checked.analysis.rules, *(["large_diff"] if checked.analysis.large else [])]
            delivery.matched_rules, delivery.analysis = rules, checked.analysis.shown()
            delivery.patch = checked.patch
            delivery.error_count, delivery.detail = 0, None
            self._audit(db, job, "task.work_checked", final=job.final, matched_rules=rules)
            if KEPT & set(rules):
                self._ready(db, job, delivery, task)
            else:
                delivery.status = "sending"
            db.flush()

        self._write(job, change)

    def _refuse(self, db: Session, job: Job, delivery: Delivery, task: Task, reason: str) -> None:
        """The work breaks a rule: it goes nowhere. Submitted work goes back to the team."""
        delivery.status, delivery.detail = "refused", reason
        db.flush()
        self._audit(db, job, "task.work_refused", final=job.final, reason=reason)
        if job.final and task.status == "in_review":
            task.feedback = f"The server refused this work: {reason}"
            return_to_team(db, task, SYSTEM, "refused_by_server")
            notify(db, task.manager_id, f"The server refused the work of task {task.id}.")

    @staticmethod
    def _ready(db: Session, job: Job, delivery: Delivery, task: Task) -> None:
        delivery.status = "checked"
        db.flush()
        if job.final and task.status == "in_review":
            notify(db, task.manager_id, f"Task {task.id} waits for your review.")

    # --- Sending -----------------------------------------------------------------------

    def _send(self, job: Job) -> None:
        if (sent := self._publish(job)) is not None:
            self._write(job, lambda db, delivery, task: self._sent(db, job, delivery, task, sent))

    def _sent(
        self, db: Session, job: Job, delivery: Delivery, task: Task, sent: tuple[int, int | None]
    ) -> None:
        self._record_sent(db, job, delivery, sent)
        self._ready(db, job, delivery, task)

    def _publish(self, job: Job) -> tuple[int, int | None] | None:
        """Push the commit to the task's branch, and open its pull request once final."""
        forge = self.forges[job.link.forge]
        number, pull = job.round, job.pull
        if job.pushed != job.commit:
            repository = self._repository(job.link)
            bundle = self.store.work(job.task_id)
            try:
                repository.push(bundle, job.commit, job.branch(number))
            except NotAhead:
                # A new attempt starts from the base again: its own branch and request.
                if pull is not None:
                    forge.close_pull(job.link.repository, pull)
                self._write(job, self._next_round)
                return None
            except WorkRefused as error:
                raise GitError(f"checked work cannot be read again: {error}") from error
        if job.final and pull is None:
            pull = forge.open_pull(job.link.repository, job.branch(number), _title(job), _body(job))
        return number, pull

    @staticmethod
    def _next_round(db: Session, delivery: Delivery, task: Task) -> None:
        delivery.branch_round += 1
        delivery.pushed_sha = delivery.pushed_at = delivery.pull_number = None

    def _record_sent(
        self, db: Session, job: Job, delivery: Delivery, sent: tuple[int, int | None]
    ) -> None:
        number, pull = sent
        if delivery.pushed_sha != job.commit:
            delivery.pushed_sha, delivery.pushed_at = job.commit, self.clock()
            self._audit(db, job, "task.work_sent", branch=job.branch(number))
        if delivery.pull_number != pull:
            delivery.pull_number = pull
            self._audit(db, job, "task.pull_opened", pull=pull)
        delivery.error_count, delivery.detail = 0, None
        db.flush()

    # --- Merging -----------------------------------------------------------------------

    def _merge(self, job: Job) -> None:
        now = self.clock()
        if job.accepted_at is not None and now > job.accepted_at + CHECKS_DEADLINE:
            self._expire(job, now - job.accepted_at)
            return
        if job.pushed != job.commit or job.pull is None:
            # Work kept on the server until a human approved it.
            if (sent := self._publish(job)) is not None:
                self._write(job, lambda db, d, task: self._record_sent(db, job, d, sent))
            return
        forge, name = self.forges[job.link.forge], job.link.repository
        checks = forge.checks(name, job.commit)
        if checks == "failed":
            self._give_back(job, f"the forge's checks failed on pull request #{job.pull}")
            return
        settled = job.pushed_at is not None and now > job.pushed_at + SETTLE
        if checks == "pending" or (checks == "none" and job.link.requires_checks) or not settled:
            self._wait(job, f"The forge's checks: {checks}.")
            return
        # The last look before the merge: an emergency stop may have taken it back.
        if not self._write(job, lambda db, delivery, task: None):
            return
        outcome = forge.merge_pull(name, job.pull, job.commit, job.link.merge_method)
        if outcome == "merged":
            self._merged(job)
        elif outcome == "conflict":
            self._give_back(job, "it conflicts with work merged meanwhile")
        elif outcome == "moved":
            self._give_back(job, f"pull request #{job.pull} was changed or closed on the forge")
        else:
            self._wait(job, "The forge does not allow the merge yet.")

    def _expire(self, job: Job, waited: timedelta) -> None:
        """Too late, unless it was merged and the answer was lost."""
        if job.pull is not None:
            try:
                forge = self.forges[job.link.forge]
                if forge.was_merged(job.link.repository, job.pull, job.commit):
                    self._merged(job)
                    return
            except ForgeError:
                if waited < 2 * CHECKS_DEADLINE:
                    raise
        self._give_back(job, "it could not be merged within a day")

    def _wait(self, job: Job, detail: str) -> None:
        def change(db: Session, delivery: Delivery, task: Task) -> None:
            delivery.next_try_at, delivery.detail = self.clock() + CHECKS_POLL, detail
            delivery.error_count = 0

        self._write(job, change)

    def _give_back(self, job: Job, reason: str) -> None:
        def change(db: Session, delivery: Delivery, task: Task) -> None:
            delivery.status, delivery.detail = "refused", reason
            db.flush()
            self._audit(db, job, "task.merge_failed", pull=job.pull, reason=reason)
            if task.status == "merging":
                task.feedback = f"This work was accepted, but {reason}."
                return_to_team(db, task, SYSTEM, "merge_failed")
                notify(db, task.manager_id, f"Task {task.id} was not merged: {reason}.")

        self._write(job, change)

    def _merged(self, job: Job) -> None:
        """Record what happened on the forge, whatever changed here in the meantime."""
        with self.sessions() as db, db.begin():
            lock_chain(db)
            delivery = db.get_one(Delivery, job.task_id, with_for_update=True)
            task = db.get_one(Task, job.task_id, with_for_update=True)
            self._audit(db, job, "task.merged", pull=job.pull, rules=sorted(job.matched_rules))
            if delivery.commit_sha != job.commit:
                return
            delivery.status, delivery.detail = "merged", None
            db.flush()
            if task.status in ("merging", "in_review"):
                transition(db, task, "done", SYSTEM, "merged")
        # The next workspace starts from what was just merged.
        self._refreshed.pop(job.project_id, None)


def _title(job: Job) -> str:
    """The task's title was written by an agent: no mention, no reference, one line."""
    words = re.sub(r"[^\w .,:;()'\"/+-]", " ", job.title)
    return f"Task {str(job.task_id)[-12:]}: {' '.join(words.split())[:150]}"


def _body(job: Job) -> str:
    rules = ", ".join(sorted(job.matched_rules)) or "none"
    return (
        f"Work of the agent `{job.identity.name}` on the SwAIrm task `{job.task_id}`.\n\n"
        f"- Commit checked by the server: `{job.commit}`\n"
        f"- Sensitive-action rules matched: {rules}\n\n"
        "SwAIrm merges this pull request once the work is accepted and the checks pass."
        " A commit added here by hand stops that."
    )


def from_env(sessions: sessionmaker[Session], store: BundleStore | None) -> Connector | None:
    """The connector, if a forge is configured; it then needs its directories."""
    github = GitHub.from_env()
    if github is None:
        return None
    directory = os.environ.get("SWAIRM_FORGE_DIR")
    if not directory or store is None:
        raise RuntimeError("Set SWAIRM_FORGE_DIR and SWAIRM_BUNDLE_DIR to use a forge.")
    return Connector(sessions, store, Path(directory), {"github": github})


Factory = Callable[[sessionmaker[Session], BundleStore | None], Connector | None]


# --- Administration --------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swairm-forge")
    commands = parser.add_subparsers(dest="command", required=True)
    connect = commands.add_parser("connect", help="connect a repository to a project")
    connect.add_argument("--project", type=uuid.UUID, required=True)
    connect.add_argument("--repository", required=True, help="owner/name")
    connect.add_argument("--merge-method", choices=MERGE_METHODS, default="merge")
    connect.add_argument(
        "--no-checks-required",
        action="store_true",
        help="merge even when the forge runs no check on a pull request",
    )
    disconnect = commands.add_parser("disconnect", help="disconnect a project's repository")
    disconnect.add_argument("--project", type=uuid.UUID, required=True)
    args = parser.parse_args(argv)
    url = os.environ.get("SWAIRM_DATABASE_URL")
    if not url:
        print("Set SWAIRM_DATABASE_URL to the database owner's account.", file=sys.stderr)
        return 2
    if args.command == "connect" and not REPOSITORY.fullmatch(args.repository):
        print("Invalid repository: expected owner/name.", file=sys.stderr)
        return 2
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with Session(engine) as db, db.begin():
            lock_chain(db)
            return _administer(db, args)
    finally:
        engine.dispose()


def _administer(db: Session, args: argparse.Namespace) -> int:
    project = db.get(Project, args.project)
    if project is None:
        print("No such project.", file=sys.stderr)
        return 1
    link = db.get(ForgeRepository, project.id)
    details: dict[str, object] = {}
    changes = (
        args.command == "disconnect" or link is None or (link.repository != args.repository.lower())
    )
    if changes:
        # What was sent to a repository means nothing in another.
        waiting = exists().where(Task.project_id == project.id, Task.status.in_(UNDER_REVIEW))
        if db.scalar(select(waiting)):
            print("Work is under review or being merged: settle it first.", file=sys.stderr)
            return 1
    if args.command == "disconnect":
        if link is None:
            print("This project has no connected repository.", file=sys.stderr)
            return 1
        db.delete(link)
    else:
        taken = db.scalar(
            select(ForgeRepository.project_id).where(
                ForgeRepository.forge == "github",
                ForgeRepository.repository == args.repository.lower(),
                ForgeRepository.project_id != project.id,
            )
        )
        if taken is not None:
            print(f"This repository is connected to project {taken}.", file=sys.stderr)
            return 1
        if link is None:
            link = ForgeRepository(project_id=project.id)
            db.add(link)
        link.forge, link.repository = "github", args.repository.lower()
        link.merge_method = args.merge_method
        link.requires_checks = not args.no_checks_required
        details = {
            "repository": link.repository,
            "merge_method": link.merge_method,
            "requires_checks": link.requires_checks,
        }
    if changes:
        db.execute(delete(Delivery).where(Delivery.project_id == project.id))
    db.flush()
    record_event(
        db,
        actor_type="system",
        actor_id=None,
        actor_name="swairm-forge",
        action=f"project.repository_{args.command}ed",
        target=f"project:{project.id}",
        details=details or None,
        project_id=project.id,
    )
    print(f"Project {project.id}: repository {args.command}ed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
