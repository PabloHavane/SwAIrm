"""The developer sub-agent's hook blocks pushes, GitHub CLI calls and forced Git commands."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / ".claude" / "hooks" / "developer-guard.sh"
BASH = shutil.which("bash") or "/bin/bash"


def run_guard(command: str) -> int:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    result = subprocess.run(  # noqa: S603 - fixed script, test input only
        [BASH, str(GUARD)], input=payload, capture_output=True, text=True, check=False
    )
    return result.returncode


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin feature/x",
        "git -C . push --tags",
        "uv run pytest && git push",
        "gh pr create --fill",
        "gh pr merge 12 --squash",
        "gh api -X PUT repos/o/r/rulesets/1",
        "git commit -m wip --no-verify",
        "git push --force-with-lease",
        "git reset --hard && git checkout --force main",
    ],
)
def test_guard_blocks_forbidden_commands(command: str) -> None:
    assert run_guard(command) == 2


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
    assert run_guard(command) == 0
