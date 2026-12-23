"""Task workspaces: creation, isolation checks and bundles (issue #81)."""

import errno
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from swairm_daemon import workspace as ws
from swairm_daemon.workspace import Workspace, WorkspaceError, WorkspaceRefused, Workspaces

GIT = shutil.which("git") or "git"
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

NAME = "worker-1"
EMAIL = "worker-1@agents.swairm.invalid"


def git(*args: str, cwd: Path) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LC_ALL": "C",
    }
    done = subprocess.run(  # noqa: S603 - fixed argv, test input only
        [GIT, "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def commit(repo: Path, name: str, content: str = "x") -> str:
    (repo / name).write_text(content)
    git("add", name, cwd=repo)
    git("commit", "-qm", name, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).strip()


@pytest.fixture
def base_bundle(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    git("init", "-q", "-b", "develop", cwd=src)
    commit(src, "README.md", "hello")
    bundle = tmp_path / "base.bundle"
    git("bundle", "create", "-q", str(bundle), "develop", cwd=src)
    return bundle


@pytest.fixture
def spaces(tmp_path: Path) -> Workspaces:
    home = tmp_path / "home"
    home.mkdir()
    return Workspaces(root=tmp_path / "tasks", state=tmp_path / "state" / "tasks", home=home)


@pytest.fixture
def space(spaces: Workspaces, base_bundle: Path) -> Workspace:
    return spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)


# --- creation ---------------------------------------------------------------


def test_fresh_workspace_has_task_branch_and_nothing_else(space: Workspace) -> None:
    assert space.path.stat().st_mode & 0o777 == 0o700
    assert space.path.parent.stat().st_mode & 0o777 == 0o700
    assert git("rev-parse", "HEAD", cwd=space.path).strip() == space.base
    assert git("branch", "--format=%(refname)", cwd=space.path).split() == [ws.TASK_REF]
    assert git("remote", cwd=space.path) == ""
    assert not (space.git_dir / "hooks").exists()
    assert not (space.git_dir / "FETCH_HEAD").exists()
    assert (space.path / "README.md").read_text() == "hello"
    assert git("config", "--file", ".git/config", "user.email", cwd=space.path).strip() == EMAIL
    space.check_integrity()


def test_workspace_root_inside_home_is_refused(tmp_path: Path, base_bundle: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    spaces = Workspaces(root=home / "tasks", state=tmp_path / "state", home=home)
    with pytest.raises(WorkspaceError, match="outside your home"):
        spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)


def test_workspace_root_containing_home_is_refused(tmp_path: Path, base_bundle: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(WorkspaceError, match="contain your home"):
        Workspaces(root=tmp_path, state=tmp_path / "state", home=home).create(
            uuid.uuid4(), base_bundle, NAME, EMAIL
        )


def test_workspace_root_writable_by_others_is_refused(
    spaces: Workspaces, base_bundle: Path
) -> None:
    spaces.root.mkdir(mode=0o700)
    spaces.root.chmod(0o777)
    with pytest.raises(WorkspaceError, match="writable by other users"):
        spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)


def test_workspace_root_symlink_is_refused(
    tmp_path: Path, spaces: Workspaces, base_bundle: Path
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    spaces.root.symlink_to(target)
    with pytest.raises(WorkspaceError, match="not a directory"):
        spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)


def test_existing_task_directory_is_refused(spaces: Workspaces, base_bundle: Path) -> None:
    task_id = uuid.uuid4()
    spaces.root.mkdir(mode=0o700)
    (spaces.root / str(task_id)).mkdir()
    with pytest.raises(WorkspaceError, match="exists already"):
        spaces.create(task_id, base_bundle, NAME, EMAIL)


def test_base_bundle_with_two_branches_is_refused(
    tmp_path: Path, spaces: Workspaces, base_bundle: Path
) -> None:
    src = tmp_path / "src"
    git("branch", "other", cwd=src)
    two = tmp_path / "two.bundle"
    git("bundle", "create", "-q", str(two), "develop", "other", cwd=src)
    with pytest.raises(WorkspaceError, match="exactly one branch"):
        spaces.create(uuid.uuid4(), two, NAME, EMAIL)


@pytest.mark.parametrize(
    ("name", "email"),
    [
        ("worker\n[core]\nhooksPath=/tmp", EMAIL),
        (NAME, "a@b\n[core]"),
        ("", EMAIL),
        (NAME, "not-an-email"),
    ],
)
def test_invalid_author_is_refused(
    spaces: Workspaces, base_bundle: Path, name: str, email: str
) -> None:
    with pytest.raises(WorkspaceError, match="author"):
        spaces.create(uuid.uuid4(), base_bundle, name, email)


def test_inherited_git_environment_is_ignored(
    tmp_path: Path, spaces: Workspaces, base_bundle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = tmp_path / "hostile.gitconfig"
    hostile.write_text("[init]\n\ttemplateDir = /nonexistent\n[user]\n\tname = operator\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(hostile))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hookspath'='/tmp'")
    space = spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)
    assert git("config", "--file", ".git/config", "user.name", cwd=space.path).strip() == NAME
    assert not (tmp_path / "elsewhere").exists()


# --- bundles ----------------------------------------------------------------


def test_no_new_commit_means_nothing_to_send(space: Workspace) -> None:
    assert space.bundle() is None


def test_bundle_carries_the_task_branch_only(tmp_path: Path, space: Workspace) -> None:
    head = commit(space.path, "work.txt")
    git("switch", "-q", "-c", "other", cwd=space.path)
    commit(space.path, "secret.txt")
    git("switch", "-q", ws.TASK_BRANCH, cwd=space.path)
    data = space.bundle()
    assert data is not None
    out = tmp_path / "out.bundle"
    out.write_bytes(data)
    assert git("bundle", "list-heads", str(out), cwd=tmp_path).split() == [head, ws.TASK_REF]
    src = tmp_path / "src"
    git("fetch", "-q", str(out), f"{ws.TASK_REF}:refs/heads/received", cwd=src)
    files = git("ls-tree", "--name-only", "received", cwd=src).split()
    assert files == ["README.md", "work.txt"]


def test_bundle_from_another_checked_out_branch_still_sends_task_only(
    tmp_path: Path, space: Workspace
) -> None:
    git("switch", "-q", "-c", "other", cwd=space.path)
    commit(space.path, "secret.txt")
    assert space.bundle() is None


def test_oversized_bundle_is_refused(space: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    commit(space.path, "big.bin", os.urandom(4096).hex())
    monkeypatch.setattr(ws, "MAX_BUNDLE_BYTES", 1024)
    with pytest.raises(WorkspaceError, match="too large"):
        space.bundle()


def test_too_many_objects_is_refused(space: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    commit(space.path, "a.txt")
    monkeypatch.setattr(ws, "MAX_BUNDLE_OBJECTS", 2)
    with pytest.raises(WorkspaceError, match="too many objects"):
        space.bundle()


@pytest.mark.parametrize(
    "planted",
    [
        "hooks/pre-commit",
        "objects/info/alternates",
        "info/grafts",
        "info/attributes",
        "shallow",
        "commondir",
        "config.worktree",
    ],
)
def test_planted_git_files_are_refused(space: Workspace, planted: str) -> None:
    commit(space.path, "work.txt")
    target = space.git_dir / planted
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("#!/bin/sh\ntouch /tmp/pwned\n")
    with pytest.raises(WorkspaceError, match="holds"):
        space.bundle()


def test_changed_git_config_is_refused(space: Workspace) -> None:
    commit(space.path, "work.txt")
    with (space.git_dir / "config").open("a") as config:
        config.write("[core]\n\tfsmonitor = touch /tmp/pwned\n")
    with pytest.raises(WorkspaceError, match="config was changed"):
        space.bundle()


def test_git_directory_replaced_by_a_link_is_refused(tmp_path: Path, space: Workspace) -> None:
    moved = tmp_path / "moved.git"
    space.git_dir.rename(moved)
    space.git_dir.symlink_to(moved)
    with pytest.raises(WorkspaceError, match="not a real directory"):
        space.bundle()


# --- paths ------------------------------------------------------------------


def read(space: Workspace, relative: str) -> str:
    fd = space.open_inside(relative)
    with os.fdopen(fd) as file:
        return file.read()


def test_open_inside_reads_a_workspace_file(space: Workspace) -> None:
    (space.path / "dir").mkdir()
    (space.path / "dir" / "f.txt").write_text("ok")
    assert read(space, "dir/f.txt") == "ok"
    assert read(space, "./dir/./f.txt") == "ok"


@pytest.mark.parametrize(
    "relative",
    ["../outside.txt", "dir/../../outside.txt", "/etc/passwd", "", "a\0b", ".git/config"],
)
def test_open_inside_refuses_escapes(tmp_path: Path, space: Workspace, relative: str) -> None:
    (tmp_path / "tasks" / "outside.txt").write_text("secret")
    (space.path / "dir").mkdir()
    with pytest.raises(WorkspaceError):
        space.open_inside(relative)


def test_open_inside_refuses_symlinked_file(tmp_path: Path, space: Workspace) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    (space.path / "link.txt").symlink_to(secret)
    with pytest.raises(WorkspaceError):
        space.open_inside("link.txt")


def test_open_inside_refuses_symlinked_directory(tmp_path: Path, space: Workspace) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (space.path / "dir").symlink_to(outside)
    with pytest.raises(WorkspaceError):
        space.open_inside("dir/secret.txt")


def test_open_inside_refuses_hard_links(tmp_path: Path, space: Workspace) -> None:
    secret = tmp_path / "tasks" / "secret.txt"
    secret.write_text("secret")
    os.link(secret, space.path / "copy.txt")
    with pytest.raises(WorkspaceError, match="plain file"):
        space.open_inside("copy.txt")


def test_open_inside_refuses_directories_and_fifos(space: Workspace) -> None:
    (space.path / "dir").mkdir()
    os.mkfifo(space.path / "pipe")
    for relative in ("dir", "pipe"):
        with pytest.raises(WorkspaceError, match="plain file"):
            space.open_inside(relative)


# --- end of task ------------------------------------------------------------


def test_remove_deletes_the_workspace(spaces: Workspaces, space: Workspace) -> None:
    spaces.remove(space.task_id)
    assert not space.path.exists()
    with pytest.raises(WorkspaceError, match="no workspace"):
        spaces.get(space.task_id)


def test_remove_does_not_follow_links_out_of_the_workspace(
    tmp_path: Path, spaces: Workspaces, space: Workspace
) -> None:
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "file").write_text("keep")
    (space.path / "link").symlink_to(keep)
    spaces.remove(space.task_id)
    assert (keep / "file").read_text() == "keep"


def test_abandon_keeps_the_workspace_on_disk_but_stops_serving_it(
    spaces: Workspaces, space: Workspace
) -> None:
    spaces.abandon(space.task_id)
    assert space.path.exists()
    with pytest.raises(WorkspaceError, match="no workspace"):
        spaces.get(space.task_id)


def test_remove_does_not_follow_a_workspace_swapped_for_a_link(
    tmp_path: Path, spaces: Workspaces, space: Workspace
) -> None:
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "file").write_text("keep")
    space.path.rename(tmp_path / "moved")
    space.path.symlink_to(keep)
    spaces.remove(space.task_id)
    assert (keep / "file").read_text() == "keep"


# --- links and history in the Git directory (review of #84) -----------------


@pytest.fixture
def foreign(tmp_path: Path) -> Path:
    """Another repository of the daemon's user, which must never be sent."""
    repo = tmp_path / "foreign"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    commit(repo, "private.txt", "operator only")
    return repo


def test_linked_object_directory_is_refused(space: Workspace, foreign: Path) -> None:
    commit(space.path, "work.txt")
    shutil.rmtree(space.git_dir / "objects" / "pack")
    (space.git_dir / "objects" / "pack").symlink_to(foreign / ".git" / "objects" / "pack")
    with pytest.raises(WorkspaceError, match="link or a special file"):
        space.bundle()


def test_linked_ref_is_refused(space: Workspace, foreign: Path) -> None:
    commit(space.path, "work.txt")
    ref = space.git_dir / "refs" / "heads" / "other"
    ref.symlink_to(foreign / ".git" / "refs" / "heads" / "main")
    with pytest.raises(WorkspaceError, match="link or a special file"):
        space.bundle()


def test_hard_linked_git_file_is_refused(tmp_path: Path, space: Workspace) -> None:
    commit(space.path, "work.txt")
    os.link(space.git_dir / "HEAD", tmp_path / "tasks" / "head-copy")
    with pytest.raises(WorkspaceError, match="link or a special file"):
        space.bundle()


def test_history_unrelated_to_the_base_is_refused(space: Workspace) -> None:
    git("switch", "-q", "--orphan", "fresh", cwd=space.path)
    commit(space.path, "unrelated.txt")
    git("branch", "-q", "-M", "fresh", ws.TASK_BRANCH, cwd=space.path)
    with pytest.raises(WorkspaceError, match="does not descend from the base"):
        space.bundle()


def test_the_daemon_runs_git_on_its_own_copy(space: Workspace) -> None:
    head = commit(space.path, "work.txt")
    assert space.bundle() is not None
    assert space.private.stat().st_mode & 0o777 == 0o700
    assert git("rev-parse", ws.TASK_REF, cwd=space.private).strip() == head
    assert not (space.private / "FETCH_HEAD").exists()


def test_root_directory_as_workspace_root_is_refused(tmp_path: Path, base_bundle: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    spaces = Workspaces(root=Path("/"), state=tmp_path / "state", home=home)
    with pytest.raises(WorkspaceError, match="contain your home"):
        spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)


def test_state_directory_open_to_others_is_refused(spaces: Workspaces, base_bundle: Path) -> None:
    spaces.state.mkdir(parents=True, mode=0o700)
    spaces.state.chmod(0o755)
    with pytest.raises(WorkspaceError, match="private to you"):
        spaces.create(uuid.uuid4(), base_bundle, NAME, EMAIL)


def test_remove_deletes_the_private_copy_too(spaces: Workspaces, space: Workspace) -> None:
    spaces.remove(space.task_id)
    assert not space.private.exists()


def test_the_same_work_always_gives_the_same_bundle(space: Workspace) -> None:
    """The server recognizes a submission sent again by its digest."""
    for n in range(30):
        (space.path / f"file-{n}.txt").write_text(f"line {n}\n" * 200)
    git("add", ".", cwd=space.path)
    git("commit", "-qm", "work", cwd=space.path)
    first = space.bundle()
    assert first is not None
    assert space.bundle() == first


@pytest.mark.parametrize(
    ("code", "final"), [(errno.EMFILE, False), (errno.ENOENT, False), (errno.EACCES, True)]
)
def test_a_passing_error_during_the_scan_does_not_end_the_task(
    space: Workspace, monkeypatch: pytest.MonkeyPatch, code: int, final: bool
) -> None:
    def scandir(path: object) -> object:
        raise OSError(code, os.strerror(code))

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        with pytest.raises(WorkspaceError) as failed:
            space.check_integrity()
    assert isinstance(failed.value, WorkspaceRefused) is final
    space.check_integrity()
