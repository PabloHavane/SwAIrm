"""The server's Git work: a copy of each project's integration branch, and agents' bundles.

A bundle comes from an untrusted daemon (ADR 0003). It is unpacked in a scratch repository
of its own, thrown away afterwards, so nothing it holds joins the project's copy. ``check``
reads it whole before anything reaches the forge: size, history, identity of the authors,
credentials, sensitive changes (``analysis``). Git runs with a scrubbed environment, no
hook, no user configuration, and limits on time, memory and output.

The only branch read or written on the forge is named by constants: this module cannot
update the approved branch.
"""

import hashlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from swairm_server.analysis import (
    Analysis,
    Change,
    analyse,
    named_by_ci,
    normalized,
    secrets_in,
)
from swairm_shared.protocol import MAX_BASE_BUNDLE_BYTES, MAX_BUNDLE_BYTES, TASK_REF

# Agents' work is merged into this branch, and no other.
TARGET_BRANCH: Final = "develop"
TARGET_REF: Final = f"refs/heads/{TARGET_BRANCH}"
# Work branches: the only ones the server pushes.
WORK_BRANCH: Final = re.compile(r"swairm/task-[0-9a-f-]{36}(-[0-9]{1,4})?")

# Provisional technical limits on what an agent may send.
MAX_OBJECTS: Final = 100_000
MAX_COMMITS: Final = 500
MAX_UNPACKED_BYTES: Final = 256 * 1024 * 1024
# What cannot be read in full is refused: neither its rules nor its secrets are known.
MAX_DIFF_BYTES: Final = 20 * 1024 * 1024
MAX_FILES: Final = 3000
MAX_PATH_CHARS: Final = 1024
MAX_PATH_DEPTH: Final = 64
# All the commits of one piece of work, without their files.
MAX_COMMITS_BYTES: Final = 1024 * 1024
MAX_CI_BYTES: Final = 2 * 1024 * 1024
GIT_SECONDS: Final = 300
# For all the commands that check one piece of work: one thread serves every project.
CHECK_SECONDS: Final = 120
# Below it, nothing is unpacked: a full disk is not the work's fault.
MIN_FREE_BYTES: Final = 512 * 1024 * 1024
_GIT_MEMORY: Final = 8 * 1024**3
# Commands that write files; the others only write their output, stopped at its limit.
_WRITERS: Final = ("init", "fetch", "bundle", "push")

# Where forges read their CI configuration.
_CI_PATHS: Final = (
    ".github",
    ".forgejo",
    ".gitea",
    ".woodpecker",
    ".woodpecker.yml",
    ".gitlab-ci.yml",
    ".gitlab",
)
_OVERRIDES: Final = {
    "core.hooksPath": "/dev/null",
    "core.fsmonitor": "false",
    "core.pager": "cat",
    "core.bigFileThreshold": "16m",
    "gc.auto": "0",
    "maintenance.auto": "false",
    "fetch.fsckObjects": "true",
    "http.followRedirects": "false",
    "push.recurseSubmodules": "no",
    "submodule.recurse": "false",
}
# Marks that make a forge skip the checks of a commit. Read on an agent's text: each part
# stays on one line, so that the time taken grows with the text's length only.
_SKIPS_CHECKS: Final = re.compile(
    r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]|^[^\S\n]*skip-checks[^\S\n]*:",
    re.IGNORECASE | re.MULTILINE,
)
_deadline: ContextVar[float | None] = ContextVar("deadline", default=None)
_SHA: Final = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


class GitError(Exception):
    """Git failed for a reason that is not the work's: try again later."""


class TooLarge(GitError):
    """The output passed its limit."""


class TooSlow(GitError):
    """The command passed its time limit."""


class WorkRefused(Exception):
    """The work breaks a rule. The message is the server's, for the agent."""


class NotAhead(Exception):
    """The work branch holds commits that this work does not follow."""


@dataclass(frozen=True)
class Remote:
    """Where a repository is, and how to reach it. ``config`` may hold a credential: it is
    given to Git in its environment, never on its command line."""

    url: str
    config: Mapping[str, str] = field(default_factory=dict, repr=False)
    protocol: str = "https"


@dataclass(frozen=True)
class Identity:
    name: str
    email: str


@dataclass(frozen=True)
class Rules:
    """The project's own settings for the analysis."""

    patterns: Sequence[str]
    max_lines: int
    max_deleted_files: int


@dataclass(frozen=True)
class Checked:
    analysis: Analysis
    # What the work changes, to read.
    patch: bytes


def _git(
    *args: str,
    git_dir: Path,
    remote: Remote | None = None,
    stdin: bytes = b"",
    max_output: int | None = None,
) -> bytes:
    """Run Git in a bare repository of ours; its output, or ``GitError``."""
    max_output = MAX_DIFF_BYTES if max_output is None else max_output
    config = {**_OVERRIDES, **(remote.config if remote else {})}
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.devnull,
        "LC_ALL": "C",
        "GIT_DIR": str(git_dir),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": remote.protocol if remote else "file",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(len(config)),
    }
    for n, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
    git, limit = shutil.which("git", path=env["PATH"]), shutil.which("prlimit", path=env["PATH"])
    if git is None or limit is None:
        raise GitError("git or prlimit is not installed")
    seconds, deadline = float(GIT_SECONDS), _deadline.get()
    if deadline is not None:
        seconds = min(seconds, deadline - time.monotonic())
    file_size = _GIT_MEMORY if args[0] in _WRITERS else max_output + 1
    with tempfile.TemporaryFile(dir=git_dir) as out:
        try:
            # No shell; every argument is built by the server or checked beforehand.
            process = subprocess.Popen(  # noqa: S603
                [limit, f"--as={_GIT_MEMORY}", f"--fsize={file_size}", git, *args],
                cwd=git_dir,
                env=env,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            raise GitError(f"git {args[0]} failed to run") from error
        with process:
            try:
                _, errors = process.communicate(stdin, timeout=max(seconds, 0))
            except BaseException as error:
                # Git's own children too: they hold the same resources.
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                if isinstance(error, subprocess.TimeoutExpired):
                    raise TooSlow(f"git {args[0]} took too long") from error
                raise
        size = out.tell()
        out.seek(0)
        if process.returncode == -signal.SIGXFSZ or size > max_output:
            raise TooLarge(f"git {args[0]}: the output is too large")
        if process.returncode != 0:
            reason = errors + out.read(4096)
            raise GitError(f"git {args[0]} failed: {_last_line(reason)}")
        return out.read()


def _last_line(output: bytes) -> str:
    lines = output.decode("ascii", "replace").strip().splitlines() or [""]
    return "".join(c if c.isprintable() else "?" for c in lines[-1])[:300]


def _new_repository(git_dir: Path) -> None:
    git_dir.mkdir(mode=0o700, parents=True)
    _git("init", "--quiet", "--bare", "--template=", git_dir=git_dir)
    # No branch is checked out here: no commit's .gitattributes may change how a diff reads.
    _git("symbolic-ref", "HEAD", "refs/heads/none", git_dir=git_dir)


def _text(output: bytes) -> str:
    return output.decode("utf-8", "surrogateescape")


def bundle_head(bundle: Path) -> tuple[str, str] | None:
    """The commit and the name of the one branch a bundle of ours carries."""
    try:
        with bundle.open("rb") as file:
            header = file.read(4096).partition(b"\n\n")[0].decode("ascii", "replace")
    except FileNotFoundError:
        return None
    for line in header.split("\n")[1:]:
        if not line.startswith(("@", "-")):
            sha, _, name = line.partition(" ")
            return sha, name
    return None


def _check_pack(bundle: Path) -> None:
    """Refuse a bundle too large to unpack, from its size and its pack's header."""
    if bundle.stat().st_size > MAX_BUNDLE_BYTES:
        raise WorkRefused("The work is too large.")
    with bundle.open("rb") as file:
        _, _, pack = file.read(1024 * 1024).partition(b"\n\n")
    if pack[:4] != b"PACK" or len(pack) < 12:
        raise WorkRefused("The work is not a valid Git bundle.")
    if int.from_bytes(pack[8:12]) > MAX_OBJECTS:
        raise WorkRefused(f"The work holds more than {MAX_OBJECTS} Git objects.")


def _changes(raw: bytes) -> list[Change]:
    """Parse ``git diff-tree -r -z --raw --numstat --no-renames``."""
    modes: dict[str, list[str]] = {}
    counts: dict[str, list[int]] = {}
    binary: set[str] = set()
    fields = iter(raw.split(b"\0"))
    for entry in fields:
        if not entry:
            continue
        if entry.startswith(b":"):
            old, new = entry[1:].split(b" ")[:2]
            path = _text(next(fields))
            seen = modes.setdefault(path, [])
            seen += [old.decode(), new.decode()]
        else:
            more, less, name = entry.split(b"\t", 2)
            path = _text(name)
            if more == b"-":
                binary.add(path)
            else:
                count = counts.setdefault(path, [0, 0])
                count[0] += int(more)
                count[1] += int(less)
    changes = []
    for path, seen in modes.items():
        # Over several commits, any unusual mode counts.
        unusual = [mode for mode in seen if mode not in ("000000", "100644")]
        added, deleted = counts.get(path, [0, 0])
        changes.append(
            Change(
                path=path,
                old_mode=seen[0],
                new_mode=unusual[0] if unusual else seen[-1],
                added=added,
                deleted=deleted,
                binary=path in binary,
            )
        )
    return changes


_DIFF: Final = ("--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none")


class Repository:
    """One project's copy of its integration branch, in a directory only the server reads."""

    def __init__(self, root: Path, project_id: uuid.UUID, remote: Remote) -> None:
        # Another repository for the same project starts from nothing.
        place = hashlib.sha256(remote.url.encode()).hexdigest()[:12]
        self._git_dir = root / "copies" / f"{project_id}-{place}.git"
        self._scratch = root / "scratch"
        self._remote = remote

    def refresh(self) -> str:
        """Bring the copy up to date; the branch's commit."""
        if not self._git_dir.exists():
            fresh = self._git_dir.with_name(f".{uuid.uuid4().hex}")
            _new_repository(fresh)
            fresh.rename(self._git_dir)
        _git(
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            self._remote.url,
            f"+{TARGET_REF}:{TARGET_REF}",
            git_dir=self._git_dir,
            remote=self._remote,
        )
        return self._commit(self._git_dir, TARGET_REF)

    def write_base(self, target: Path) -> bool:
        """Write the bundle task workspaces start from, if it changed."""
        head = self._commit(self._git_dir, TARGET_REF)
        if bundle_head(target) == (head, TARGET_REF):
            return False
        part = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
        try:
            _git("bundle", "create", "--quiet", str(part), TARGET_REF, git_dir=self._git_dir)
            if part.stat().st_size > MAX_BASE_BUNDLE_BYTES:
                raise GitError("the repository is too large for a base bundle")
            part.chmod(0o600)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
        return True

    @staticmethod
    def _commit(git_dir: Path, ref: str) -> str:
        sha = _git("rev-parse", "--verify", f"{ref}^{{commit}}", git_dir=git_dir).decode().strip()
        if not _SHA.fullmatch(sha):
            raise GitError("unexpected commit name")
        return sha

    @contextmanager
    def _unpacked(self, bundle: Path, commit: str) -> Iterator[Path]:
        """A scratch repository that holds the bundle's commits on top of the copy."""
        _check_pack(bundle)
        if shutil.disk_usage(self._git_dir).free < MIN_FREE_BYTES:
            raise GitError("the disk is nearly full")
        base = self._commit(self._git_dir, TARGET_REF)
        scratch = self._scratch / uuid.uuid4().hex
        try:
            _new_repository(scratch)
            alternates = scratch / "objects" / "info" / "alternates"
            alternates.parent.mkdir(exist_ok=True)
            alternates.write_text(f"{self._git_dir / 'objects'}\n", encoding="utf-8")
            _git("update-ref", TARGET_REF, base, git_dir=scratch)
            try:
                _git(
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--no-write-fetch-head",
                    str(bundle),
                    f"{TASK_REF}:{TASK_REF}",
                    git_dir=scratch,
                )
            except TooLarge, TooSlow:
                raise
            except GitError as error:
                raise WorkRefused("Git cannot read the work, or does not know its base.") from error
            if self._commit(scratch, TASK_REF) != commit:
                raise WorkRefused("The work does not hold the commit it announced.")
            yield scratch
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def check(self, bundle: Path, commit: str, author: Identity, rules: Rules) -> Checked:
        """Read the whole work; ``WorkRefused`` if nothing could make it acceptable."""
        budget = _deadline.set(time.monotonic() + CHECK_SECONDS)
        try:
            with self._unpacked(bundle, commit) as git_dir:
                _check_history(git_dir, author)
                return _analyse(git_dir, self._commit_base(git_dir), rules)
        except TooLarge as error:
            raise WorkRefused("The work is too large to check: split it.") from error
        except TooSlow as error:
            raise WorkRefused("The work takes too long to check: split it.") from error
        finally:
            _deadline.reset(budget)

    @staticmethod
    def _commit_base(git_dir: Path) -> str:
        return _git("merge-base", TARGET_REF, TASK_REF, git_dir=git_dir).decode().strip()

    def push(self, bundle: Path, commit: str, branch: str) -> None:
        """Send checked work to its work branch: forward only, and to no other branch."""
        if not WORK_BRANCH.fullmatch(branch):
            raise ValueError("not a work branch")
        with self._unpacked(bundle, commit) as git_dir:
            try:
                _git(
                    "push",
                    "--porcelain",
                    "--no-follow-tags",
                    self._remote.url,
                    f"{commit}:refs/heads/{branch}",
                    git_dir=git_dir,
                    remote=self._remote,
                )
            except GitError as error:
                if self._is_behind(git_dir, branch, commit):
                    raise NotAhead from error
                raise

    def _is_behind(self, git_dir: Path, branch: str, commit: str) -> bool:
        """Whether the forge's work branch holds something this commit does not follow."""
        ref = f"refs/heads/{branch}"
        listed = _git("ls-remote", self._remote.url, ref, git_dir=git_dir, remote=self._remote)
        held = listed.decode("ascii", "replace").partition("\t")[0]
        if not _SHA.fullmatch(held):
            return False
        try:
            _git("merge-base", "--is-ancestor", held, commit, git_dir=git_dir)
        except GitError:
            return True
        return False


def _in_time() -> None:
    """Between the steps that Git does not run: its commands watch the time themselves."""
    deadline = _deadline.get()
    if deadline is not None and time.monotonic() > deadline:
        raise TooSlow("the check took too long")


def _raw_commits(git_dir: Path, commits: bytes) -> list[bytes]:
    """The commits as the forge would receive them, headers included."""
    output = _git(
        "cat-file",
        "--batch",
        "--buffer",
        git_dir=git_dir,
        stdin=commits,
        max_output=MAX_COMMITS_BYTES,
    )
    raw, start = [], 0
    while start < len(output):
        end = output.index(b"\n", start)
        size = int(output[start:end].split()[2])
        raw.append(output[end + 1 : end + 1 + size])
        start = end + size + 2
    return raw


def _check_history(git_dir: Path, author: Identity) -> None:
    new = (TASK_REF, f"^{TARGET_REF}")
    objects = _git("rev-list", "--objects", *new, git_dir=git_dir)
    names = b"".join(line.split(b" ", 1)[0] + b"\n" for line in objects.splitlines())
    if not names:
        raise WorkRefused("The work holds no new commit.")
    sizes = _git(
        "cat-file", "--batch-check=%(objectsize)", "--buffer", git_dir=git_dir, stdin=names
    )
    if sum(int(size) for size in sizes.split()) > MAX_UNPACKED_BYTES:
        raise WorkRefused("The work is too large once unpacked.")
    parents = _git("rev-list", "--parents", *new, git_dir=git_dir).splitlines()
    if len(parents) > MAX_COMMITS:
        raise WorkRefused(f"The work holds more than {MAX_COMMITS} commits.")
    if any(len(line.split()) != 2 for line in parents):
        raise WorkRefused("The work must be a line of commits, without merges.")
    people = _git("log", "--format=%an%n%ae%n%cn%n%ce", *new, git_dir=git_dir)
    expected = [author.name, author.email] * 2 * len(parents)
    if _text(people).split("\n")[:-1] != expected:
        raise WorkRefused("Every commit must be made under the agent's own Git identity.")


def _oversized(path: str) -> bool:
    return len(path) > MAX_PATH_CHARS or path.count("/") > MAX_PATH_DEPTH


def _analyse(git_dir: Path, base: str, rules: Rules) -> Checked:
    diff = ("diff-tree", "-r", *_DIFF)
    new = (TASK_REF, f"^{TARGET_REF}")
    listing = ("-z", "--raw", "--numstat")
    net = _changes(_git(*diff, *listing, base, TASK_REF, git_dir=git_dir))
    commits = _git("rev-list", *new, git_dir=git_dir)
    history = _changes(
        _git(*diff, *listing, "--no-commit-id", "--stdin", git_dir=git_dir, stdin=commits)
    )
    if len(net) > MAX_FILES or len(history) > MAX_FILES:
        raise TooLarge("too many files")
    # As written, then in the form the rules read.
    if any(_oversized(change.path) or _oversized(normalized(change.path)) for change in history):
        raise WorkRefused("A path is too long or too deep.")
    raw = _raw_commits(git_dir, commits)
    if any(b"\nencoding " in commit.partition(b"\n\n")[0] for commit in raw):
        raise WorkRefused("Commit messages must be in UTF-8: a commit declares another encoding.")
    # Everything the forge would receive: each commit's added lines, even in files Git takes
    # for binary, the commits themselves and the paths.
    added = _git("log", "-p", "-U0", "--text", "--format=", *_DIFF, *new, git_dir=git_dir).decode(
        "latin-1"
    )
    messages = b"\n".join(raw).decode("latin-1")
    _in_time()
    if _SKIPS_CHECKS.search(messages):
        raise WorkRefused(
            "A commit message asks the forge to skip its checks. Start again without it."
        )
    texts = (
        "\n".join(line[1:] for line in added.split("\n") if line.startswith("+")),
        messages,
        "\n".join(change.path for change in history),
    )
    if kinds := sorted({kind for text in texts for kind in secrets_in(text)}):
        raise WorkRefused(
            f"The work contains what looks like a credential ({', '.join(kinds)}), in a file or"
            " in an earlier commit. Start again without it: removing it in a new commit is not"
            " enough. If it is real, tell your operator to revoke it."
        )
    patch = _git(*diff, "-p", base, TASK_REF, git_dir=git_dir)
    changed = "\n".join(
        line for line in patch.decode("latin-1").split("\n") if line.startswith(("+", "-"))
    )
    _in_time()
    result = analyse(
        net,
        changed,
        project_patterns=rules.patterns,
        ci_names=_ci_names(git_dir),
        history=history,
        max_lines=rules.max_lines,
        max_deleted_files=rules.max_deleted_files,
    )
    _in_time()
    return Checked(result, patch)


def _ci_names(git_dir: Path) -> frozenset[str] | None:
    try:
        return named_by_ci(_ci_configuration(git_dir))
    except TooLarge:
        # The project's own files, not the work's fault: a human decides.
        return None


def _ci_configuration(git_dir: Path) -> str:
    """The CI configuration of the integration branch, as one text."""
    tree = _git("ls-tree", "-r", "-z", TARGET_REF, "--", *_CI_PATHS, git_dir=git_dir)
    blobs = b"".join(
        entry.split(b"\t")[0].split()[2] + b"\n"
        for entry in tree.split(b"\0")
        if entry and entry.split()[1] == b"blob"
    )
    if not blobs:
        return ""
    return _text(
        _git(
            "cat-file", "--batch", "--buffer", git_dir=git_dir, stdin=blobs, max_output=MAX_CI_BYTES
        )
    )
