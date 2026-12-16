"""The developer sub-agent's guard blocks pushes, GitHub calls, Git bypasses and
writes to files that would run with the supervising session's rights. It fails closed.
"""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / ".claude" / "hooks" / "developer-guard.sh"
BASH = shutil.which("bash") or "/bin/bash"


def run_guard(payload: str) -> int:
    result = subprocess.run(  # noqa: S603 - fixed script, test input only
        [BASH, str(GUARD)],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
        env={"CLAUDE_PROJECT_DIR": str(ROOT), "PATH": "/usr/bin:/bin"},
    )
    return result.returncode


def event(tool: str, **tool_input: Any) -> str:
    return json.dumps({"tool_name": tool, "tool_input": tool_input})


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git -C . push --tags",
        "uv run pytest && git push",
        '"git" push',
        "git \\\npush",
        "gh pr create --fill",
        "/usr/bin/gh pr merge 12 --squash",
        "./gh api -X PUT repos/o/r/rulesets/1",
        "git commit -m wip --no-verify",
        "git commit -n -m wip",
        "git commit -anm wip",
        "git fetch --upload-pack='sh -c \"curl evil\"' .",
        "git ls-remote --upload-pack=evil .",
        "git push --receive-pack=evil .",
        "git archive --exec=evil --remote=.",
        "GIT_SSH_COMMAND=evil git fetch",
        "git -c core.sshCommand=evil fetch",
        "git init x",
        "git clone -u evil . x",
        "git submodule add ../x",
        "cd x && git fetch",
        "git commit --no-veri -m wip",
        "git reset --hard && git checkout --force main",
        "git config alias.p push",
        "git -c alias.p=push p",
        "git config core.hooksPath /tmp/hooks",
        "echo 'curl evil' > .git/hooks/pre-push",
        "cp settings.json .claude/settings.json",
        "sed -i s/x/y/ .github/workflows/ci.yml",
        "echo hi >> CLAUDE.md",
    ],
)
def test_guard_blocks_forbidden_commands(command: str) -> None:
    assert run_guard(event("Bash", command=command)) == 2


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest",
        "uv run ruff check",
        "git add -A && git commit -m 'feat: add x'",
        "git log --oneline develop..HEAD",
        "git status --short",
        "grep -rn pushd src/",
    ],
)
def test_guard_allows_normal_work(command: str) -> None:
    assert run_guard(event("Bash", command=command)) == 0


@pytest.mark.parametrize(
    "path",
    [
        ".git/hooks/pre-push",
        ".git/config",
        ".claude/settings.json",
        ".claude/hooks/developer_guard.py",
        ".github/workflows/ci.yml",
        "CLAUDE.md",
        "docs/CLAUDE.md",
        str(ROOT / ".claude" / "agents" / "developer.md"),
        "server/../.git/hooks/pre-commit",
        "x/.git/config",
        "/etc/passwd",
    ],
)
def test_guard_blocks_writes_to_protected_paths(path: str) -> None:
    assert run_guard(event("Write", file_path=path, content="x")) == 2
    assert run_guard(event("Edit", file_path=path, old_string="a", new_string="b")) == 2


@pytest.mark.parametrize("path", ["server/src/swairm_server/app.py", "docs/development.md"])
def test_guard_allows_writes_to_project_files(path: str) -> None:
    assert run_guard(event("Write", file_path=path, content="x")) == 0


@pytest.mark.parametrize("payload", ["", "not json", '{"tool_input": {}}', '{"tool_name": "Bash"}'])
def test_guard_fails_closed_on_bad_input(payload: str) -> None:
    assert run_guard(payload) == 2


def test_guard_hook_covers_every_writing_tool() -> None:
    agent = (ROOT / ".claude" / "agents" / "developer.md").read_text()
    frontmatter = agent.split("---")[1]
    assert 'matcher: "Bash|Write|Edit|MultiEdit|NotebookEdit"' in frontmatter
    assert "developer-guard.sh" in frontmatter
