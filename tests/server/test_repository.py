"""The server's Git work on agents' bundles, against real repositories (ADR 0003)."""

import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from swairm_server import repository
from swairm_server.analysis import Analysis, analyse, secrets_in
from swairm_server.repository import (
    TARGET_REF,
    GitError,
    Identity,
    NotAhead,
    Remote,
    Repository,
    Rules,
    WorkRefused,
    bundle_head,
)

pytestmark = pytest.mark.skipif(
    not (shutil.which("git") and shutil.which("prlimit")), reason="needs git and prlimit"
)

AGENT = Identity("worker-1", "agent-1@agents.swairm.invalid")
RULES = Rules(patterns=(), max_lines=1000, max_deleted_files=20)


def git(cwd: Path, *args: str, who: Identity = AGENT) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": who.name,
        "GIT_AUTHOR_EMAIL": who.email,
        "GIT_COMMITTER_NAME": who.name,
        "GIT_COMMITTER_EMAIL": who.email,
    }
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@dataclass
class Forge:
    """A repository on a forge, and a clone where an agent works."""

    root: Path
    bare: Path
    clone: Path

    @property
    def remote(self) -> Remote:
        return Remote(str(self.bare), protocol="file")

    def commit(
        self, files: dict[str, str | bytes], message: str = "Work", **options: Identity
    ) -> str:
        for name, content in files.items():
            path = self.clone / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
        git(self.clone, "add", "--all", "--force")
        git(self.clone, "commit", "--quiet", "-m", message, **options)
        return git(self.clone, "rev-parse", "HEAD")

    def start(self) -> None:
        """A fresh task branch from the integration branch."""
        git(self.clone, "checkout", "--quiet", "-B", "task", "develop")

    def bundle(self) -> Path:
        path = self.root / f"{uuid.uuid4().hex}.bundle"
        git(self.clone, "bundle", "create", "--quiet", str(path), "develop..task")
        return path


@pytest.fixture
def forge(tmp_path: Path) -> Forge:
    bare, clone = tmp_path / "forge.git", tmp_path / "clone"
    git(tmp_path, "init", "--quiet", "--bare", str(bare))
    git(tmp_path, "init", "--quiet", "-b", "develop", str(clone))
    forge = Forge(tmp_path, bare, clone)
    ci = "jobs:\n  a:\n    run: python build/pack.py\n"
    forge.commit({"a.txt": "one\n", "build/pack.py": "1\n", ".github/workflows/ci.yml": ci}, "Base")
    git(clone, "push", "--quiet", str(bare), "develop")
    forge.start()
    return forge


@pytest.fixture
def repo(forge: Forge, tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "server", uuid.uuid4(), forge.remote)
    repo.refresh()
    return repo


def test_the_base_bundle_follows_the_integration_branch(forge: Forge, repo: Repository) -> None:
    target = forge.root / "base.bundle"
    assert repo.write_base(target)
    assert bundle_head(target) == (git(forge.clone, "rev-parse", "develop"), TARGET_REF)
    assert target.stat().st_mode & 0o077 == 0
    assert not repo.write_base(target)
    git(forge.root, "clone", "--quiet", str(target), "-b", "develop", "copy")
    assert (forge.root / "copy" / "a.txt").read_text() == "one\n"


def test_ordinary_work_is_analysed_and_shown(forge: Forge, repo: Repository) -> None:
    commit = forge.commit({"a.txt": "one\ntwo\n", "b.txt": "new\n"})
    checked = repo.check(forge.bundle(), commit, AGENT, RULES)
    assert not checked.analysis.sensitive
    assert (checked.analysis.files, checked.analysis.added, checked.analysis.deleted) == (2, 2, 0)
    assert checked.patch is not None and b"+two" in checked.patch
    assert list((forge.root / "server" / "scratch").iterdir()) == []


def test_sensitive_changes_are_found_in_every_commit(forge: Forge, repo: Repository) -> None:
    forge.commit({".github/workflows/new.yml": "on: push\n", "b.txt": "b\n"})
    (forge.clone / ".github/workflows/new.yml").unlink()
    commit = forge.commit({"build/pack.py": "2\n"})
    analysis = repo.check(forge.bundle(), commit, AGENT, RULES).analysis
    assert analysis.rules == ("S1", "S8")
    assert analysis.files == 2


def test_binary_files_links_and_modes(forge: Forge, repo: Repository) -> None:
    (forge.clone / "link").symlink_to("/etc/passwd")
    (forge.clone / "a.txt").chmod(0o755)
    commit = forge.commit({"image.dat": b"\0\1\2", "odd\tname": "x\n"})
    analysis = repo.check(forge.bundle(), commit, AGENT, RULES).analysis
    assert set(analysis.matches["S5"]) == {"link", "a.txt", "image.dat"}
    assert analysis.matches["S7"] == ["odd\\tname"]


def test_attributes_sent_by_the_agent_hide_nothing(forge: Forge, repo: Repository) -> None:
    commit = forge.commit({".gitattributes": "* -diff\n", "a.txt": "changed\n"})
    checked = repo.check(forge.bundle(), commit, AGENT, RULES)
    assert checked.patch is not None and b"+changed" in checked.patch
    assert "S5" not in checked.analysis.rules


@pytest.mark.parametrize("where", ["file", "binary", "message", "earlier"])
def test_a_credential_is_refused_wherever_it_is(forge: Forge, repo: Repository, where: str) -> None:
    token = "ghp_" + "a1" * 18
    if where == "file":
        commit = forge.commit({"b.txt": f"token = {token}\n"})
    elif where == "binary":
        commit = forge.commit({"b.dat": b"\0\0" + token.encode() + b"\0"})
    elif where == "message":
        commit = forge.commit({"b.txt": "b\n"}, f"Work\n\n- {token}")
    else:
        forge.commit({"b.txt": f"{token}\n"})
        commit = forge.commit({"b.txt": "clean\n"})
    with pytest.raises(WorkRefused, match="GitHub token") as refused:
        repo.check(forge.bundle(), commit, AGENT, RULES)
    assert token not in str(refused.value)


def test_removing_an_old_credential_is_allowed(forge: Forge, repo: Repository) -> None:
    git(forge.clone, "checkout", "--quiet", "develop")
    forge.commit({"old.txt": "ghp_" + "a1" * 18 + "\n"})
    git(forge.clone, "push", "--quiet", str(forge.bare), "develop")
    repo.refresh()
    forge.start()
    commit = forge.commit({"old.txt": "\n"})
    assert repo.check(forge.bundle(), commit, AGENT, RULES).patch is not None


def test_commits_made_under_another_name_are_refused(forge: Forge, repo: Repository) -> None:
    forge.commit({"b.txt": "b\n"}, who=Identity("Ada", "ada@example.org"))
    commit = forge.commit({"c.txt": "c\n"})
    with pytest.raises(WorkRefused, match="identity"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_merges_and_unrelated_histories_are_refused(forge: Forge, repo: Repository) -> None:
    git(forge.clone, "checkout", "--quiet", "-b", "side")
    forge.commit({"side.txt": "s\n"})
    git(forge.clone, "checkout", "--quiet", "task")
    forge.commit({"b.txt": "b\n"})
    git(forge.clone, "merge", "--quiet", "--no-edit", "side")
    with pytest.raises(WorkRefused, match="without merges"):
        repo.check(forge.bundle(), git(forge.clone, "rev-parse", "HEAD"), AGENT, RULES)
    git(forge.clone, "checkout", "--quiet", "--orphan", "fresh")
    commit = forge.commit({"c.txt": "c\n"})
    git(forge.clone, "branch", "--quiet", "-f", "task", "fresh")
    with pytest.raises(WorkRefused, match="without merges"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_a_bundle_must_hold_what_it_announced(forge: Forge, repo: Repository) -> None:
    first = forge.commit({"b.txt": "b\n"})
    forge.commit({"c.txt": "c\n"})
    with pytest.raises(WorkRefused, match="announced"):
        repo.check(forge.bundle(), first, AGENT, RULES)
    junk = forge.root / "junk.bundle"
    junk.write_bytes(b"# v2 git bundle\n" + first.encode() + b" refs/heads/task\n\nPACK")
    with pytest.raises(WorkRefused, match="valid"):
        repo.check(junk, first, AGENT, RULES)
    junk.write_bytes(junk.read_bytes() + b"\0\0\0\2\0\0\0\1junk")
    with pytest.raises(WorkRefused, match="cannot read"):
        repo.check(junk, first, AGENT, RULES)


def test_work_from_an_unknown_base_is_refused(forge: Forge, repo: Repository) -> None:
    git(forge.clone, "checkout", "--quiet", "develop")
    forge.commit({"later.txt": "l\n"})
    forge.start()
    commit = forge.commit({"b.txt": "b\n"})
    with pytest.raises(WorkRefused, match="base"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_limits(forge: Forge, repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    commit = forge.commit({"b.txt": "b\n" * 5000})
    bundle = forge.bundle()
    with monkeypatch.context() as patch:
        patch.setattr(repository, "MAX_DIFF_BYTES", 1)
        patch.setattr(repository, "MAX_OBJECTS", 1)
        with pytest.raises(WorkRefused, match="objects"):
            repo.check(bundle, commit, AGENT, RULES)
    with monkeypatch.context() as patch:
        patch.setattr(repository, "MAX_UNPACKED_BYTES", 100)
        with pytest.raises(WorkRefused, match="unpacked"):
            repo.check(bundle, commit, AGENT, RULES)
    with monkeypatch.context() as patch:
        patch.setattr(repository, "MAX_DIFF_BYTES", 5000)
        with pytest.raises(WorkRefused, match="too large to check"):
            repo.check(bundle, commit, AGENT, RULES)
    with monkeypatch.context() as patch:
        patch.setattr(repository, "MAX_FILES", 0)
        with pytest.raises(WorkRefused, match="too large to check"):
            repo.check(bundle, commit, AGENT, RULES)
    with monkeypatch.context() as patch:
        patch.setattr(repository, "CHECK_SECONDS", 0)
        with pytest.raises(WorkRefused, match="too long"):
            repo.check(bundle, commit, AGENT, RULES)
    assert repo.check(bundle, commit, AGENT, RULES).analysis.rules == ()


def test_the_servers_own_trouble_is_not_the_works_fault(
    forge: Forge, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = forge.commit({"b.txt": "b\n"})
    monkeypatch.setattr(repository, "MIN_FREE_BYTES", 2**62)
    with pytest.raises(GitError, match="disk"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_an_unreadable_ci_configuration_leaves_the_decision_to_a_human(
    forge: Forge, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repository, "_ci_names", lambda git_dir: None)
    commit = forge.commit({"b.txt": "b\n"})
    assert repo.check(forge.bundle(), commit, AGENT, RULES).analysis.rules == ("S7",)


@pytest.mark.parametrize("mark", ["[skip ci]", "[CI skip]", "[no ci]", "x\n\nskip-checks: true"])
def test_a_commit_cannot_ask_to_skip_the_checks(forge: Forge, repo: Repository, mark: str) -> None:
    commit = forge.commit({"b.txt": "b\n"}, message=f"Add b {mark}")
    with pytest.raises(WorkRefused, match="skip its checks"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_a_message_made_of_line_breaks_takes_no_time(forge: Forge, repo: Repository) -> None:
    message = "a" + "\n" * 900_000 + "b"
    started = time.monotonic()
    assert not repository._SKIPS_CHECKS.search(message)
    assert not secrets_in(message)
    assert time.monotonic() - started < 5
    tree = git(forge.clone, "rev-parse", "HEAD^{tree}")
    path = forge.root / "message"
    path.write_text(message + "\n" * 200_000 + "c")
    commit = git(forge.clone, "commit-tree", tree, "-p", "HEAD", "-F", str(path))
    git(forge.clone, "reset", "--quiet", "--hard", commit)
    with pytest.raises(WorkRefused, match="too large to check"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_a_message_cannot_hide_behind_an_encoding(forge: Forge, repo: Repository) -> None:
    git(forge.clone, "config", "i18n.commitEncoding", "UTF-7")
    commit = forge.commit({"b.txt": "b\n"})
    with pytest.raises(WorkRefused, match="UTF-8"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


@pytest.mark.parametrize("path", ["d/" * 70 + "f", "/".join(["d" * 200] * 6), "\u2100" * 70])
def test_a_path_that_costs_too_much_to_check_is_refused(
    forge: Forge, repo: Repository, path: str
) -> None:
    commit = forge.commit({path: "b\n"})
    with pytest.raises(WorkRefused, match="path is too"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_the_time_limit_covers_the_servers_own_reading(
    forge: Forge, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(*args: Any, **options: Any) -> Analysis:
        repository._deadline.set(0.0)
        return analyse(*args, **options)

    monkeypatch.setattr(repository, "analyse", slow)
    commit = forge.commit({"b.txt": "b\n"})
    with pytest.raises(WorkRefused, match="too long"):
        repo.check(forge.bundle(), commit, AGENT, RULES)


def test_work_is_sent_to_its_branch_forward_only(forge: Forge, repo: Repository) -> None:
    branch = f"swairm/task-{uuid.uuid4()}"
    first = forge.commit({"b.txt": "b\n"})
    repo.push(forge.bundle(), first, branch)
    second = forge.commit({"b.txt": "c\n"})
    repo.push(forge.bundle(), second, branch)
    repo.push(forge.bundle(), second, branch)
    assert git(forge.bare, "rev-parse", branch) == second
    # A new attempt starts over from the base: it does not follow the earlier work.
    git(forge.clone, "reset", "--quiet", "--hard", "develop")
    other = forge.commit({"d.txt": "d\n"})
    with pytest.raises(NotAhead):
        repo.push(forge.bundle(), other, branch)
    assert git(forge.bare, "rev-parse", branch) == second


@pytest.mark.parametrize("branch", ["main", "develop", "swairm/task-x", "refs/heads/main"])
def test_no_other_branch_can_be_written(forge: Forge, repo: Repository, branch: str) -> None:
    commit = forge.commit({"b.txt": "b\n"})
    with pytest.raises(ValueError, match="work branch"):
        repo.push(forge.bundle(), commit, branch)


def test_an_unreachable_forge_is_not_the_works_fault(forge: Forge, repo: Repository) -> None:
    commit = forge.commit({"b.txt": "b\n"})
    bundle = forge.bundle()
    forge.bare.rename(forge.root / "gone.git")
    with pytest.raises(GitError):
        repo.refresh()
    with pytest.raises(GitError):
        repo.push(bundle, commit, f"swairm/task-{uuid.uuid4()}")


def test_a_credential_never_shows() -> None:
    remote = Remote("https://example.org/a.git", {"http.extraHeader": "Authorization: x"})
    assert "Authorization" not in repr(remote)
