"""Task workspaces: one fresh, isolated Git workspace per task (issue #81).

The daemon creates each workspace under the policy's ``workspace_root``, from a
base bundle sent by the server, and builds the bundles of the agent's work from it
(ADR 0003, ADR 0005). The agent writes into the workspace and may be
prompt-injected, so the daemon:

- runs Git with a scrubbed environment and no system or global configuration,
  with hooks and the file system monitor turned off on the command line;
- refuses a workspace whose Git directory was changed in a way that could run
  code or pull in foreign objects (config, hooks, alternates, grafts, shallow);
- reaches files only through ``open_inside``, which refuses absolute paths,
  ``..``, symbolic links and hard links;
- sends nothing but the task branch, within size and object caps.

The daemon cannot stop the agent's own tools from reading outside the workspace:
that depends on the agent's configuration (docs/task-workspaces.md).
"""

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

log = logging.getLogger(__name__)

TASK_BRANCH = "task"
TASK_REF = f"refs/heads/{TASK_BRANCH}"
# Technical caps on what leaves the operator's machine and on what the daemon
# unpacks; the server applies its own (ADR 0003).
MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_BUNDLE_OBJECTS = 100_000
MAX_BASE_BUNDLE_BYTES = 512 * 1024 * 1024
MAX_PATH_LENGTH = 1024
GIT_TIMEOUT_SECONDS = 120

_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REF = re.compile(r"^refs/heads/[A-Za-z0-9._/-]{1,200}$")
AUTHOR_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
AUTHOR_EMAIL = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}@[a-z0-9][a-z0-9.-]{0,252}$")

# Files in the Git directory that change which objects or history Git sees, or
# that the daemon's Git commands could act on. None may exist in a workspace.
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


class WorkspaceError(Exception):
    """A workspace cannot be created, used or sent; nothing was done."""


def _git_env(home: Path) -> dict[str, str]:
    """A scrubbed environment: no inherited GIT_* variable, no user configuration."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }


# Command-line settings override the repository's own configuration.
_GIT_OVERRIDES = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "protocol.allow=never",
)


def _git(*args: str, cwd: Path, home: Path, git_dir: Path | None = None) -> str:
    env = _git_env(home)
    # Never look for a repository above the directory Git runs in.
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
    if git_dir is not None:
        env["GIT_DIR"] = str(git_dir)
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
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1:] or [""]
        raise WorkspaceError(f"git {args[0]} failed: {detail[0][:200]}")
    return done.stdout


def check_root(root: Path, home: Path) -> Path:
    """Return the workspace root, created if missing, once it is safe to use.

    It must lie outside the operator's home directory, be a real directory (not
    a symbolic link) owned by the daemon's user, and be writable by no one else.
    """
    if not root.is_absolute():
        raise WorkspaceError("the workspace root must be an absolute path")
    real_home = Path(os.path.realpath(home))
    real_root = Path(os.path.realpath(root))
    if real_root == real_home or real_root.is_relative_to(real_home):
        raise WorkspaceError("the workspace root must lie outside your home directory")
    if real_home.is_relative_to(real_root) and real_root != Path("/"):
        raise WorkspaceError("the workspace root must not contain your home directory")
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as error:
        raise WorkspaceError("cannot create the workspace root") from error
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError("the workspace root is not a directory")
    if info.st_uid != os.getuid():
        raise WorkspaceError("the workspace root belongs to another user")
    if info.st_mode & 0o022:
        raise WorkspaceError("the workspace root is writable by other users")
    return root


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


@dataclass
class Workspace:
    """One task's workspace. ``base`` and ``config`` are kept in the daemon's
    memory, where the agent cannot change them."""

    task_id: uuid.UUID
    path: Path
    base: str
    config: bytes
    home: Path

    @property
    def git_dir(self) -> Path:
        return self.path / ".git"

    def check_integrity(self) -> None:
        """Refuse a Git directory the agent changed in a way the daemon does not allow."""
        try:
            info = self.git_dir.lstat()
        except OSError as error:
            raise WorkspaceError("the workspace has no Git directory") from error
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceError("the workspace Git directory is not a real directory")
        for name in _FORBIDDEN_IN_GIT_DIR:
            if os.path.lexists(self.git_dir / name):
                raise WorkspaceError(f"the workspace Git directory holds {name}")
        try:
            config = (self.git_dir / "config").read_bytes()
        except OSError as error:
            raise WorkspaceError("the workspace Git config cannot be read") from error
        if config != self.config:
            raise WorkspaceError("the workspace Git config was changed")

    def bundle(self) -> bytes | None:
        """The task branch's new commits as a checked bundle; None if there are none."""
        self.check_integrity()
        git_dir = self.git_dir
        head = _git(
            "rev-parse",
            "--verify",
            "--quiet",
            f"{TASK_REF}^{{commit}}",
            cwd=self.path,
            home=self.home,
            git_dir=git_dir,
        ).strip()
        if not _SHA.match(head):
            raise WorkspaceError("the task branch is missing")
        if head == self.base:
            return None
        span = f"{self.base}..{TASK_REF}"
        count = _git(
            "rev-list", "--count", "--objects", span, cwd=self.path, home=self.home, git_dir=git_dir
        ).strip()
        if not count.isdigit():
            raise WorkspaceError("cannot count the objects to send")
        if int(count) == 0:
            return None
        if int(count) > MAX_BUNDLE_OBJECTS:
            raise WorkspaceError("the work holds too many objects to send")
        with tempfile.TemporaryDirectory(prefix="swairm-bundle-") as scratch:
            out = Path(scratch) / "work.bundle"
            _git(
                "bundle",
                "create",
                "--quiet",
                str(out),
                span,
                cwd=self.path,
                home=self.home,
                git_dir=git_dir,
            )
            if out.stat().st_size > MAX_BUNDLE_BYTES:
                raise WorkspaceError("the work is too large to send")
            heads = _git(
                "bundle", "list-heads", str(out), cwd=self.path, home=self.home, git_dir=git_dir
            ).splitlines()
            if heads != [f"{head} {TASK_REF}"]:
                raise WorkspaceError("the bundle carries more than the task branch")
            _git(
                "bundle",
                "verify",
                "--quiet",
                str(out),
                cwd=self.path,
                home=self.home,
                git_dir=git_dir,
            )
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
    """The daemon's task workspaces, all under one root."""

    root: Path
    home: Path = field(default_factory=Path.home)
    _open: dict[uuid.UUID, Workspace] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def create(
        self, task_id: uuid.UUID, base_bundle: Path, author_name: str, author_email: str
    ) -> Workspace:
        """Create a fresh workspace for a task from the server's base bundle.

        The task branch starts at the bundle's one branch. The workspace has no
        remote, no hooks, and a local config the daemon wrote and remembers.
        """
        if not AUTHOR_NAME.match(author_name) or not AUTHOR_EMAIL.match(author_email):
            raise WorkspaceError("invalid author identity")
        root = check_root(self.root, self.home)
        with self._lock:
            if task_id in self._open:
                raise WorkspaceError("the task already has a workspace")
        sha, ref = _base_head(base_bundle, root, self.home)
        path = root / str(task_id)
        try:
            path.mkdir(mode=0o700)
        except OSError as error:
            raise WorkspaceError(
                "the task workspace exists already or cannot be created"
            ) from error
        try:
            workspace = self._initialise(
                task_id, path, base_bundle, sha, ref, author_name, author_email
            )
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise
        with self._lock:
            self._open[task_id] = workspace
        return workspace

    def _initialise(
        self,
        task_id: uuid.UUID,
        path: Path,
        bundle: Path,
        sha: str,
        ref: str,
        name: str,
        email: str,
    ) -> Workspace:
        home = self.home
        _git(
            "init",
            "--quiet",
            "--template=",
            f"--initial-branch={TASK_BRANCH}",
            str(path),
            cwd=path,
            home=home,
        )
        git_dir = path / ".git"
        _git(
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            str(bundle),
            ref,
            cwd=path,
            home=home,
            git_dir=git_dir,
        )
        _git("reset", "--quiet", "--hard", sha, cwd=path, home=home, git_dir=git_dir)
        for leftover in ("FETCH_HEAD", "ORIG_HEAD"):
            (git_dir / leftover).unlink(missing_ok=True)
        # The agent commits under its own identity, never its operator's.
        config = git_dir / "config"
        for key, value in (("user.name", name), ("user.email", email)):
            _git("config", "--file", str(config), key, value, cwd=path, home=home)
        return Workspace(
            task_id=task_id,
            path=path,
            base=sha,
            config=config.read_bytes(),
            home=home,
        )

    def get(self, task_id: uuid.UUID) -> Workspace:
        with self._lock:
            workspace = self._open.get(task_id)
        if workspace is None:
            raise WorkspaceError("the task has no workspace")
        return workspace

    def remove(self, task_id: uuid.UUID) -> None:
        """Delete a finished task's workspace."""
        with self._lock:
            workspace = self._open.pop(task_id, None)
        if workspace is not None:
            # rmtree never follows symbolic links found inside the tree.
            shutil.rmtree(workspace.path, ignore_errors=True)

    def abandon(self, task_id: uuid.UUID) -> None:
        """Stop serving a task's workspace and leave it on disk for the operator.

        Called by the emergency stop: the daemon never touches it again.
        """
        with self._lock:
            workspace = self._open.pop(task_id, None)
        if workspace is not None:
            log.warning("task workspace abandoned, left for inspection: %s", workspace.path)
