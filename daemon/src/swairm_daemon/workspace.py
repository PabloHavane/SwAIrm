"""Task workspaces: one fresh, isolated Git workspace per task (issue #81).

The daemon creates each workspace under the policy's ``workspace_root``, from a
base bundle sent by the server, and builds the bundles of the agent's work
(ADR 0003, ADR 0005). The agent writes into the workspace and may be
prompt-injected, and Git warns that running Git inside an untrusted ``.git`` is
unsafe (git(1), SECURITY). So the daemon:

- keeps a private repository per task, outside the workspace; once the agent has
  the workspace, the daemon only fetches the task branch from it into that
  private repository, and runs every other Git command there;
- runs Git with a scrubbed environment, no system or global configuration, hooks
  and the file system monitor off, and local file transport only;
- refuses a workspace whose Git directory holds links, special files, hard-linked
  files, a changed config, or files that pull in foreign objects, before and
  after the fetch;
- sends only commits that descend from the base, on the task branch, within size
  and object caps;
- reaches workspace files only through ``open_inside``, which refuses absolute
  paths, ``..``, symbolic links and hard links.

The daemon cannot stop the agent's own tools from reading outside the workspace:
that depends on the agent's configuration (docs/internals/task-workspaces.md).
"""

import errno
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

from swairm_shared import protocol

log = logging.getLogger(__name__)

TASK_BRANCH = protocol.TASK_REF.removeprefix("refs/heads/")
TASK_REF = protocol.TASK_REF
BASE_REF = "refs/heads/base"
# Technical caps on what leaves the operator's machine and on what the daemon
# unpacks; the server applies its own (ADR 0003).
MAX_BUNDLE_BYTES = protocol.MAX_BUNDLE_BYTES
MAX_BUNDLE_OBJECTS = 100_000
MAX_BASE_BUNDLE_BYTES = protocol.MAX_BASE_BUNDLE_BYTES
MAX_PATH_LENGTH = 1024
GIT_TIMEOUT_SECONDS = 120

_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REF = re.compile(r"^refs/heads/[A-Za-z0-9._/-]{1,200}$")
AUTHOR_NAME = re.compile(protocol.AGENT_NAME_PATTERN)
AUTHOR_EMAIL = re.compile(protocol.AGENT_EMAIL_PATTERN)

# Files in the Git directory that change which objects or history Git sees, or
# that could run code. None may exist in a workspace.
_FORBIDDEN_IN_GIT_DIR = (
    "hooks",
    "commondir",
    "shallow",
    "config.worktree",
    "info/attributes",
    "info/grafts",
    "objects/info/alternates",
    "objects/info/http-alternates",
)

# Command-line settings override any repository configuration.
_GIT_OVERRIDES = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    # One thread, so that the same commits always give the same bundle: the server
    # recognizes a submission sent again by its digest.
    "-c",
    "pack.threads=1",
)


class WorkspaceError(Exception):
    """A workspace cannot be created, used or sent; nothing was done."""


class WorkspaceRefused(WorkspaceError):
    """The daemon refuses the workspace's content for good: its Git directory was
    tampered with, or the work breaks a rule (history, size, references)."""


def _run_git(
    args: tuple[str, ...], cwd: Path, home: Path, git_dir: Path | None, work_tree: bool
) -> subprocess.CompletedProcess[str]:
    # A scrubbed environment: no inherited GIT_* variable, no user configuration,
    # local file transport only, no lazy fetch, no replacement objects.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        # Never look for a repository above the directory Git runs in.
        "GIT_CEILING_DIRECTORIES": str(cwd.parent),
    }
    if git_dir is not None:
        env["GIT_DIR"] = str(git_dir)
        if work_tree:
            env["GIT_WORK_TREE"] = str(git_dir.parent)
    git = shutil.which("git", path=env["PATH"])
    if git is None:
        raise WorkspaceError("git is not installed")
    try:
        # No shell; every argument is built by the daemon or checked beforehand.
        done = subprocess.run(  # noqa: S603
            [git, *_GIT_OVERRIDES, *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git {args[0]} failed to run") from error
    return done


def _git_status(*args: str, cwd: Path, home: Path, git_dir: Path) -> int:
    """Run Git in a bare repository; return its exit code."""
    return _run_git(args, cwd, home, git_dir, work_tree=False).returncode


def _git(
    *args: str, cwd: Path, home: Path, git_dir: Path | None = None, work_tree: bool = True
) -> str:
    """Run Git; return its output, or raise ``WorkspaceError`` if it fails."""
    done = _run_git(args, cwd, home, git_dir, work_tree)
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1:] or [""]
        raise WorkspaceError(f"git {args[0]} failed: {detail[0][:200]}")
    return done.stdout


def _private_dir(path: Path) -> Path:
    """Create ``path`` if missing; refuse it unless it is a real directory of ours,
    writable by no one else."""
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as error:
        raise WorkspaceError(f"cannot create {path}") from error
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError(f"{path} is not a directory")
    if info.st_uid != os.getuid():
        raise WorkspaceError(f"{path} belongs to another user")
    if info.st_mode & 0o022:
        raise WorkspaceError(f"{path} is writable by other users")
    return path


def check_root(root: Path, home: Path) -> Path:
    """Return the workspace root, created if missing, once it is safe to use.

    It must lie outside the operator's home directory and not contain it, be a
    real directory (not a symbolic link) owned by the daemon's user, and be
    writable by no one else.
    """
    if not root.is_absolute():
        raise WorkspaceError("the workspace root must be an absolute path")
    real_home = Path(os.path.realpath(home))
    real_root = Path(os.path.realpath(root))
    if real_root == real_home or real_root.is_relative_to(real_home):
        raise WorkspaceError("the workspace root must lie outside your home directory")
    if real_home.is_relative_to(real_root):
        raise WorkspaceError("the workspace root must not contain your home directory")
    return _private_dir(root)


def _base_head(bundle: Path, cwd: Path, home: Path) -> tuple[str, str]:
    """The one branch a base bundle carries, as (sha, ref)."""
    try:
        info = bundle.lstat()
    except OSError as error:
        raise WorkspaceError("the base bundle cannot be read") from error
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BASE_BUNDLE_BYTES:
        raise WorkspaceError("the base bundle is not a regular file within the size cap")
    heads = _git("bundle", "list-heads", str(bundle), cwd=cwd, home=home).splitlines()
    if len(heads) != 1:
        raise WorkspaceError("the base bundle must carry exactly one branch")
    sha, _, ref = heads[0].partition(" ")
    if not _SHA.match(sha) or not _REF.match(ref):
        raise WorkspaceError("the base bundle carries an unexpected reference")
    return sha, ref


# Trouble of this machine, or a file that Git removed meanwhile: not the workspace's fault.
_PASSING_ERRORS: Final = frozenset(
    {
        errno.EAGAIN,
        errno.EINTR,
        errno.EIO,
        errno.EMFILE,
        errno.ENFILE,
        errno.ENOBUFS,
        errno.ENOMEM,
        errno.ESTALE,
    }
)


def _unreadable(error: OSError, message: str) -> WorkspaceError:
    """The error to raise: tried again if it may pass, final otherwise."""
    if error.errno in _PASSING_ERRORS:
        return WorkspaceError(f"{message} for now")
    return WorkspaceRefused(message)


def _scan_git_dir(git_dir: Path, config: bytes) -> None:
    """Refuse a Git directory with anything but plain directories and plain,
    single-link files, with a forbidden file, or with a changed config."""
    try:
        info = git_dir.lstat()
    except OSError as error:
        raise _unreadable(error, "the workspace has no Git directory") from error
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceRefused("the workspace Git directory is not a real directory")
    for name in _FORBIDDEN_IN_GIT_DIR:
        if os.path.lexists(git_dir / name):
            raise WorkspaceRefused(f"the workspace Git directory holds {name}")
    pending = [git_dir]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    entry_info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(entry_info.st_mode):
                        pending.append(Path(entry.path))
                    elif not stat.S_ISREG(entry_info.st_mode) or entry_info.st_nlink != 1:
                        raise WorkspaceRefused(
                            "the workspace Git directory holds a link or a special file"
                        )
        except FileNotFoundError as error:
            # The agent's own Git may be writing: its temporary files come and go.
            raise WorkspaceError("the workspace Git directory changed during its check") from error
        except OSError as error:
            raise _unreadable(error, "the workspace Git directory cannot be read") from error
    try:
        current = (git_dir / "config").read_bytes()
    except OSError as error:
        raise _unreadable(error, "the workspace Git config cannot be read") from error
    if current != config:
        raise WorkspaceRefused("the workspace Git config was changed")


@dataclass
class Workspace:
    """One task's workspace and the daemon's private repository for it.

    ``base`` and ``config`` are kept in the daemon's memory, where the agent
    cannot change them.
    """

    task_id: uuid.UUID
    path: Path
    private: Path
    base: str
    config: bytes
    home: Path

    @property
    def git_dir(self) -> Path:
        return self.path / ".git"

    def check_integrity(self) -> None:
        """Refuse a Git directory the agent changed in a way the daemon does not allow."""
        _scan_git_dir(self.git_dir, self.config)

    def _private_git(self, *args: str) -> str:
        return _git(*args, cwd=self.private, home=self.home, git_dir=self.private, work_tree=False)

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        # Exit code 1 means "not an ancestor"; anything else is a Git failure.
        code = _git_status("merge-base", "--is-ancestor", ancestor, descendant,
                           cwd=self.private, home=self.home, git_dir=self.private)  # fmt: skip
        if code not in (0, 1):
            raise WorkspaceError("git merge-base failed")
        return code == 0

    def bundle(self) -> bytes | None:
        """The task branch's new commits as a checked bundle; None if there are none."""
        self.check_integrity()
        # Git reads the workspace only through upload-pack, which limits what a
        # repository can make it do (git(1), SECURITY).
        self._private_git(
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-recurse-submodules",
            str(self.path),
            f"+{TASK_REF}:{TASK_REF}",
        )
        self.check_integrity()
        head = self._private_git("rev-parse", "--verify", f"{TASK_REF}^{{commit}}").strip()
        if not _SHA.match(head):
            raise WorkspaceRefused("the task branch is missing")
        if head == self.base:
            return None
        if not self._is_ancestor(self.base, head):
            raise WorkspaceRefused("the task branch does not descend from the base")
        # Its prerequisites are then the base or its ancestors, which the server has.
        span = f"{self.base}..{head}"
        count = self._private_git("rev-list", "--count", "--objects", span).strip()
        if not count.isdigit():
            raise WorkspaceError("cannot count the objects to send")
        if int(count) > MAX_BUNDLE_OBJECTS:
            raise WorkspaceRefused("the work holds too many objects to send")
        with tempfile.TemporaryDirectory(prefix="swairm-bundle-") as scratch:
            out = Path(scratch) / "work.bundle"
            self._private_git("bundle", "create", "--quiet", str(out), f"{self.base}..{TASK_REF}")
            if out.stat().st_size > MAX_BUNDLE_BYTES:
                raise WorkspaceRefused("the work is too large to send")
            heads = self._private_git("bundle", "list-heads", str(out)).splitlines()
            if heads != [f"{head} {TASK_REF}"]:
                raise WorkspaceRefused("the bundle carries more than the task branch")
            self._private_git("bundle", "verify", "--quiet", str(out))
            return out.read_bytes()

    def open_inside(self, relative: str) -> int:
        """Open a regular file of the workspace for reading; return its descriptor.

        Refuses absolute paths, ``..``, the Git directory, symbolic links at any
        step and files with more than one hard link. Each step is opened without
        following links, relative to the previous one, so a link swapped in
        between a check and the open cannot redirect it.
        """
        parts = _relative_parts(relative)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(self.path, flags | os.O_DIRECTORY)
        except OSError as error:
            raise WorkspaceError("the workspace cannot be opened") from error
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            file_fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fd)
        except OSError as error:
            raise WorkspaceError("the path is outside the workspace or not a plain file") from error
        finally:
            os.close(fd)
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(file_fd)
            raise WorkspaceError("the path is not a plain file of the workspace")
        return file_fd


def _relative_parts(relative: str) -> tuple[str, ...]:
    if not relative or len(relative) > MAX_PATH_LENGTH or "\0" in relative:
        raise WorkspaceError("invalid path")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise WorkspaceError("the path must be relative to the workspace, without '..'")
    if path.parts[0] == ".git":
        raise WorkspaceError("the Git directory is out of reach")
    return path.parts


@dataclass
class Workspaces:
    """The daemon's task workspaces under ``root``, and its private repositories
    under ``state``, a directory of the daemon's own."""

    root: Path
    state: Path
    home: Path = field(default_factory=Path.home)
    _open: dict[uuid.UUID, Workspace] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def check(self) -> None:
        """Refuse an unsafe workspace root or state directory."""
        check_root(self.root, self.home)
        try:
            self.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise WorkspaceError(f"cannot create {self.state.parent}") from error
        _private_dir(self.state)
        if self.state.stat().st_mode & 0o077:
            raise WorkspaceError(f"{self.state} must be private to you: chmod 700 it")

    def create(
        self, task_id: uuid.UUID, base_bundle: Path, author_name: str, author_email: str
    ) -> Workspace:
        """Create a fresh workspace for a task from the server's base bundle.

        The task branch starts at the bundle's one branch. The workspace has no
        remote, no hooks, and a local config the daemon wrote and remembers.
        """
        if not AUTHOR_NAME.fullmatch(author_name) or not AUTHOR_EMAIL.fullmatch(author_email):
            raise WorkspaceError("invalid author identity")
        self.check()
        with self._lock:
            if task_id in self._open:
                raise WorkspaceError("the task already has a workspace")
        sha, ref = _base_head(base_bundle, self.root, self.home)
        path = self.root / str(task_id)
        private = self.state / f"{task_id}.git"
        made: list[Path] = []
        try:
            for directory in (path, private):
                try:
                    directory.mkdir(mode=0o700)
                except OSError as error:
                    raise WorkspaceError(
                        "the task workspace exists already or cannot be created"
                    ) from error
                made.append(directory)
            workspace = self._initialise(
                task_id, path, private, base_bundle, (sha, ref), (author_name, author_email)
            )
        except BaseException:
            for directory in made:
                shutil.rmtree(directory, ignore_errors=True)
            raise
        with self._lock:
            self._open[task_id] = workspace
        return workspace

    def _initialise(
        self,
        task_id: uuid.UUID,
        path: Path,
        private: Path,
        bundle: Path,
        head: tuple[str, str],
        author: tuple[str, str],
    ) -> Workspace:
        home = self.home
        sha, ref = head
        fetch = ("-c", "protocol.file.allow=always", "fetch", "--quiet", "--no-tags")
        _git("init", "--quiet", "--bare", "--template=", str(private), cwd=private, home=home)
        _git(*fetch, "--no-write-fetch-head", str(bundle), f"{ref}:{BASE_REF}",
             cwd=private, home=home, git_dir=private, work_tree=False)  # fmt: skip
        _git("init", "--quiet", "--template=", f"--initial-branch={TASK_BRANCH}", str(path),
             cwd=path, home=home)  # fmt: skip
        git_dir = path / ".git"
        _git(*fetch, "--no-recurse-submodules", str(bundle), ref,
             cwd=path, home=home, git_dir=git_dir)  # fmt: skip
        _git("reset", "--quiet", "--hard", sha, cwd=path, home=home, git_dir=git_dir)
        for leftover in ("FETCH_HEAD", "ORIG_HEAD"):
            (git_dir / leftover).unlink(missing_ok=True)
        # The agent commits under its own identity, never its operator's.
        config = git_dir / "config"
        for key, value in zip(("user.name", "user.email"), author, strict=True):
            _git("config", "--file", str(config), key, value, cwd=path, home=home)
        return Workspace(
            task_id=task_id,
            path=path,
            private=private,
            base=sha,
            config=config.read_bytes(),
            home=home,
        )

    def open_tasks(self) -> list[uuid.UUID]:
        """The tasks whose workspace the daemon currently serves."""
        with self._lock:
            return list(self._open)

    def get(self, task_id: uuid.UUID) -> Workspace:
        with self._lock:
            workspace = self._open.get(task_id)
        if workspace is None:
            raise WorkspaceError("the task has no workspace")
        return workspace

    def remove(self, task_id: uuid.UUID) -> None:
        """Delete a finished task's workspace and private repository."""
        with self._lock:
            workspace = self._open.pop(task_id, None)
        if workspace is not None:
            # rmtree never follows symbolic links, at the top or inside the tree.
            shutil.rmtree(workspace.path, ignore_errors=True)
            shutil.rmtree(workspace.private, ignore_errors=True)

    def abandon(self, task_id: uuid.UUID) -> None:
        """Stop serving a task's workspace and leave it on disk for the operator.

        Called by the emergency stop: the daemon never touches it again.
        """
        with self._lock:
            workspace = self._open.pop(task_id, None)
        if workspace is not None:
            log.warning(
                "task workspace abandoned, left for inspection: %s (daemon copy: %s)",
                workspace.path,
                workspace.private,
            )
