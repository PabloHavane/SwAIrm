"""Local commands reach the running daemon by signal; nothing else can drive it."""

import os
import signal
import uuid
from pathlib import Path
from typing import Any

import anyio
import pytest

from swairm_daemon import cli
from swairm_daemon.config import ConfigError, Settings
from swairm_daemon.control import LocalControl, Refused, State
from swairm_daemon.policy import CHECKLIST_VERSION, Policy
from swairm_daemon.transfer import Transfer

POLICY = Policy(
    isolation_checklist=CHECKLIST_VERSION,
    workspace_root="/srv/tasks",
    allowed_tools=frozenset({"submit_work"}),
)
TRANSFER = Transfer("swairm.example.org", None, "swd_x")
SETTINGS = Settings(url="wss://swairm.example.org/api/daemon/connect", token="swd_x")  # noqa: S106


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the connection with one that waits forever."""

    async def run(*args: Any) -> None:
        await anyio.sleep_forever()

    monkeypatch.setattr(cli, "run", run)
    # Offline, reports never leave: do not wait for them.
    monkeypatch.setattr(cli, "STOP_REPORT_SECONDS", 0.01)
    monkeypatch.setattr(cli, "WITHDRAW_REPORT_SECONDS", 0.01)


def _serve_and_signal(control: LocalControl, *signals: signal.Signals) -> None:
    async def scenario() -> None:
        with anyio.fail_after(5):
            await _scenario()

    async def _scenario() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(cli.supervise, SETTINGS, control)
            await anyio.sleep(0.05)
            for signum in signals:
                os.kill(os.getpid(), signum)
                await anyio.sleep(0.05)
        # serve returned on its own: the task group ended.

    anyio.run(scenario)


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("signum", cli.EMERGENCY_SIGNALS)
def test_ctrl_c_and_stop_are_the_emergency_stop(signum: signal.Signals) -> None:
    control = LocalControl(POLICY)
    task = uuid.uuid4()
    control.accept_task(task)

    _serve_and_signal(control, signum)

    assert control.state is State.STOPPED
    assert [r.event for r in control.outbox.take()] == ["task_abandoned", "emergency_stop"]


@pytest.mark.usefixtures("offline")
def test_pause_resume_then_withdraw() -> None:
    control = LocalControl(POLICY)

    _serve_and_signal(control, signal.SIGUSR1, signal.SIGUSR2, signal.SIGQUIT)

    assert control.state is State.WITHDRAWN
    assert [r.event for r in control.outbox.take()] == ["paused", "resumed", "withdrawn"]


def test_commands_need_a_running_daemon(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="No daemon"):
        cli.send_command("stop", tmp_path / "daemon.pid")


def test_a_stale_pid_file_is_not_trusted(tmp_path: Path) -> None:
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text("999999999\n")
    pid_file.chmod(0o600)

    with pytest.raises(ConfigError, match="No daemon"):
        cli.send_command("stop", pid_file)


def test_the_pid_file_lives_in_a_private_directory(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)

    with pytest.raises(ConfigError, match="chmod 700"):
        cli._write_pid(shared / "daemon.pid")

    private = tmp_path / "private"
    lock = cli._write_pid(private / "daemon.pid")
    try:
        assert (private / "daemon.pid").read_text() == f"{os.getpid()}\n"
        assert (private / "daemon.pid").stat().st_mode & 0o777 == 0o600
        assert private.stat().st_mode & 0o777 == 0o700
        assert cli._held(private / "daemon.pid")
        with pytest.raises(ConfigError, match="already running"):
            cli._write_pid(private / "daemon.pid")
    finally:
        os.close(lock)
    assert not cli._held(private / "daemon.pid")


def test_a_stale_pid_file_naming_a_live_process_is_not_trusted(tmp_path: Path) -> None:
    """After a crash, the PID may belong to another process: the lock tells."""
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text(f"{os.getpid()}\n")
    pid_file.chmod(0o600)

    with pytest.raises(ConfigError, match="No daemon"):
        cli.send_command("pause", pid_file)


def test_only_the_daemon_command_line_is_accepted() -> None:
    assert not cli._is_daemon(os.getpid())  # pytest is not the daemon


def test_a_workspace_root_inside_home_fails_closed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    policy = POLICY.model_copy(update={"workspace_root": str(home / "tasks")})
    control, tasks = cli.local_control(
        policy, TRANSFER, home=home, state=tmp_path / "state" / "tasks"
    )
    assert control.policy is None
    assert tasks is None
    with pytest.raises(Refused):
        control.check_tool("submit_work")


def test_a_safe_workspace_root_wires_the_emergency_stop(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    policy = POLICY.model_copy(update={"workspace_root": str(tmp_path / "tasks")})
    control, tasks = cli.local_control(
        policy, TRANSFER, home=home, state=tmp_path / "state" / "tasks"
    )
    assert control.policy is policy
    assert (tmp_path / "tasks").is_dir()
    assert tasks is not None
    assert control.abandon_workspace == tasks.workspaces.abandon
    assert control.send_work_in_progress == tasks.mark_withdrawn
