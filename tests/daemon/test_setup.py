"""``swairm-daemon setup`` writes private files, and only once the operator agrees (issue #45)."""

import stat
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from swairm_daemon import cli
from swairm_daemon.agent_socket import MANAGEMENT_TOOLS as SERVED_TO_MANAGERS
from swairm_daemon.agent_socket import SERVER_TOOLS
from swairm_daemon.config import ConfigError, read_token
from swairm_daemon.policy import load_policy
from swairm_daemon.setup import (
    MANAGEMENT_TOOLS,
    WORKER_TOOLS,
    Prompts,
    read_default_agent,
    read_server,
    run_setup,
    server_address,
)

TOKEN = "swd_" + "a" * 43
AGENT = "0b9f6c1e-5a55-7d2c-9a41-1f7f3c0d2e11"


def _prompts(*answers: str) -> tuple[Prompts, list[str]]:
    left, said = list(answers), list[str]()

    def ask(question: str) -> str:
        said.append(question)
        return left.pop(0)

    return Prompts(ask=ask, ask_secret=ask, say=said.append), said


@pytest.fixture
def setup(tmp_path: Path) -> Callable[..., list[str]]:
    def run(*answers: str) -> list[str]:
        prompts, said = _prompts(*answers)
        run_setup(tmp_path / "config", tmp_path / "agent" / "default-agent", prompts=prompts)
        return said

    return run


def test_a_worker_gets_a_careful_policy(tmp_path: Path, setup: Callable[..., list[str]]) -> None:
    said = setup("https://swairm.example.org/", TOKEN, "", "yes")
    config = tmp_path / "config"
    assert read_server(config) == "wss://swairm.example.org"
    assert read_token(config / "daemon-token") == TOKEN
    policy = load_policy(config / "policy.toml")
    assert policy.checklist_acknowledged
    assert policy.allowed_tools == set(WORKER_TOOLS)
    assert policy.management_agents == frozenset()
    assert policy.max_concurrent_tasks == 1
    assert read_default_agent(tmp_path / "agent" / "default-agent") is None
    assert not any(TOKEN in line for line in said)
    assert stat.S_IMODE(config.stat().st_mode) == 0o700
    names = {path.name for path in config.iterdir()}
    assert names == {"server", "daemon-token", "policy.toml"}
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in config.iterdir())


def test_a_manager_speaks_for_its_own_id_only(
    tmp_path: Path, setup: Callable[..., list[str]]
) -> None:
    setup("swairm.example.org", TOKEN, "2", "not an id", AGENT.upper(), "yes")
    policy = load_policy(tmp_path / "config" / "policy.toml")
    assert policy.management_agents == {AGENT}
    assert policy.allowed_tools == set(MANAGEMENT_TOOLS)
    assert read_default_agent(tmp_path / "agent" / "default-agent") == uuid.UUID(AGENT)


def test_the_token_is_kept_for_the_same_instance_only(
    tmp_path: Path, setup: Callable[..., list[str]]
) -> None:
    setup("swairm.example.org", TOKEN, "1", "yes")
    setup("", "", "1", "yes")
    token = tmp_path / "config" / "daemon-token"
    assert read_token(token) == TOKEN
    # A token never goes to another instance than its own: it is asked again.
    setup("other.example.org", "", "swd_other", "1", "yes")
    assert read_token(token) == "swd_other"


@pytest.mark.parametrize("answer", ["", "no", "y"])
def test_nothing_is_written_without_the_checklist(
    tmp_path: Path, setup: Callable[..., list[str]], answer: str
) -> None:
    with pytest.raises(ConfigError):
        setup("swairm.example.org", TOKEN, "1", answer)
    assert list((tmp_path / "config").iterdir()) == []


@pytest.mark.parametrize("address", ["http://swairm.example.org", "", "wss://a/b", "ws://a", "u@h"])
def test_the_address_must_lead_to_tls(address: str) -> None:
    with pytest.raises(ConfigError):
        server_address(address)


def test_the_roles_get_tools_that_exist() -> None:
    assert set(WORKER_TOOLS) == {"wait_for_task", "submit_work", "report_failure", *SERVER_TOOLS}
    assert set(MANAGEMENT_TOOLS) == {"wait_for_events", *SERVED_TO_MANAGERS}


def test_run_without_a_server_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path)
    assert cli.main(["run"]) == 1
    assert "setup" in capsys.readouterr().err
