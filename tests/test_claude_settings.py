"""The committed Claude Code settings keep the sandbox and read restrictions for every
contributor (docs/development.md, "Working with Claude Code").
"""

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def load_settings() -> dict[str, Any]:
    settings: dict[str, Any] = json.loads((ROOT / ".claude" / "settings.json").read_text())
    return settings


def test_sandbox_is_on_and_fails_closed() -> None:
    sandbox = load_settings()["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False


# Excluded commands run with the user's credentials: any change must be reviewed here.
REVIEWED_EXCLUDED_COMMANDS = {
    "git push",
    "git fetch",
    "git pull",
    *(f"gh pr {sub} *" for sub in ("view", "diff", "checks", "list")),
    *(f"gh pr {sub} *" for sub in ("create", "edit", "merge", "comment")),
    *(f"gh issue {sub} *" for sub in ("view", "list", "create", "edit", "comment")),
    *(f"gh run {sub} *" for sub in ("view", "list", "watch")),
    "gh api *",  # read-only, enforced by the session guard
}


def test_only_reviewed_commands_leave_the_sandbox() -> None:
    excluded = load_settings()["sandbox"]["excludedCommands"]
    assert set(excluded) == REVIEWED_EXCLUDED_COMMANDS
    assert len(excluded) == len(REVIEWED_EXCLUDED_COMMANDS)


def test_network_is_limited_to_the_package_index() -> None:
    network = load_settings()["sandbox"]["network"]
    assert network["allowedDomains"] == ["pypi.org", "files.pythonhosted.org"]
    assert {"github.com", "*.github.com", "*.githubusercontent.com"} <= set(
        network["deniedDomains"]
    )


def test_credentials_are_hidden() -> None:
    settings = load_settings()
    credentials = settings["sandbox"]["credentials"]
    assert {"path": "~/.config/gh", "mode": "deny"} in credentials["files"]
    hidden_vars = {entry["name"] for entry in credentials["envVars"] if entry["mode"] == "deny"}
    assert {"GH_TOKEN", "GITHUB_TOKEN"} <= hidden_vars
    deny = settings["permissions"]["deny"]
    assert "Read(~/.config/gh/**)" in deny
    assert "Read(~/.ssh/**)" in deny


def test_file_tools_write_only_in_the_working_directories() -> None:
    assert load_settings()["permissions"]["blockWritesOutsideWorkingDirectories"] is True


def test_settings_hold_no_machine_specific_path() -> None:
    text = (ROOT / ".claude" / "settings.json").read_text()
    assert "/home/" not in text
    assert "/Users/" not in text
