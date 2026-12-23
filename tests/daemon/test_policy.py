"""The local policy file: strict, private, fail closed."""

from pathlib import Path

import pytest

from swairm_daemon.config import ConfigError
from swairm_daemon.policy import CHECKLIST_VERSION, load_policy

VALID = f"""
isolation_checklist = {CHECKLIST_VERSION}
workspace_root = "/srv/swairm-tasks"
allowed_tools = ["wait_for_task", "submit_work"]
"""


def _policy_file(tmp_path: Path, content: str, mode: int = 0o600) -> Path:
    path = tmp_path / "policy.toml"
    path.write_text(content)
    path.chmod(mode)
    return path


def test_a_valid_policy_gets_the_safe_defaults(tmp_path: Path) -> None:
    policy = load_policy(_policy_file(tmp_path, VALID))

    assert policy.checklist_acknowledged
    assert policy.allowed_tools == {"wait_for_task", "submit_work"}
    assert policy.max_concurrent_tasks == 1
    assert policy.max_task_duration.total_seconds() == 2 * 3600
    assert policy.work_in_progress_interval.total_seconds() == 15 * 60


def test_tools_are_denied_by_default(tmp_path: Path) -> None:
    policy = load_policy(_policy_file(tmp_path, 'workspace_root = "/srv/tasks"'))

    assert policy.allowed_tools == frozenset()
    assert policy.management_agents == frozenset()
    assert not policy.checklist_acknowledged


def test_management_agents_are_listed_by_id(tmp_path: Path) -> None:
    agent = "0b9f6c1e-5a55-7d2c-9a41-1f7f3c0d2e11"
    policy = load_policy(_policy_file(tmp_path, VALID + f'management_agents = ["{agent}"]'))
    assert policy.management_agents == {agent}


@pytest.mark.parametrize(
    "content",
    [
        "not = [toml",
        VALID + "server_may_override = true",
        VALID + 'max_concurrent_tasks = "3"',
        VALID + "max_concurrent_tasks = 0",
        VALID + "max_task_minutes = 100000",
        VALID + "work_in_progress_minutes = 0",
        VALID.replace("/srv/swairm-tasks", "relative/dir"),
        VALID.replace("/srv/swairm-tasks", "/srv/../etc"),
        VALID.replace("/srv/swairm-tasks", "/"),
        VALID.replace('"submit_work"', '"wait_for_task"'),
        VALID.replace('"submit_work"', '"Submit Work"'),
        "allowed_tools = []",
        VALID + 'management_agents = ["*"]',
        VALID + 'management_agents = ["0B9F6C1E-5A55-7D2C-9A41-1F7F3C0D2E11"]',
        VALID + "management_agents = [[]]",
    ],
)
def test_invalid_policies_are_refused(tmp_path: Path, content: str) -> None:
    with pytest.raises(ConfigError):
        load_policy(_policy_file(tmp_path, content))


def test_an_older_checklist_is_not_an_acknowledgement(tmp_path: Path) -> None:
    content = VALID.replace(
        f"isolation_checklist = {CHECKLIST_VERSION}",
        f"isolation_checklist = {CHECKLIST_VERSION - 1}",
    )
    assert not load_policy(_policy_file(tmp_path, content)).checklist_acknowledged


def test_a_policy_others_can_write_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="chmod 600"):
        load_policy(_policy_file(tmp_path, VALID, mode=0o620))


def test_a_missing_policy_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot open"):
        load_policy(tmp_path / "missing.toml")
