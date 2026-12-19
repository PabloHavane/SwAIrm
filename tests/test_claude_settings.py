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


def test_only_known_commands_leave_the_sandbox() -> None:
    excluded = set(load_settings()["sandbox"]["excludedCommands"])
    allowed_prefixes = ("gh pr ", "gh issue ", "gh run ")
    for command in excluded:
        assert command in {"git push", "git fetch", "git pull"} or command.startswith(
            allowed_prefixes
        ), command
    # These run shell commands or hand any API call to the user's token.
    assert not any(command.startswith(("gh alias", "gh extension")) for command in excluded)


def test_github_is_unreachable_from_the_sandbox() -> None:
    network = load_settings()["sandbox"]["network"]
    assert {"github.com", "*.github.com", "*.githubusercontent.com"} <= set(
        network["deniedDomains"]
    )
    assert not any("github" in domain for domain in network["allowedDomains"])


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
