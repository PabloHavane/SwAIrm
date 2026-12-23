"""``swairm-daemon``: run this machine's daemon, and control it locally.

    swairm-daemon setup     (asks what it needs, and writes the files below)
    swairm-daemon run [--server wss://swairm.example.org] [--token-file PATH] [--policy PATH]
    swairm-daemon pause | resume | withdraw | stop
    swairm-daemon mcp       (started by the agent: its stdio MCP server)

In the terminal running the daemon, Ctrl+C is the emergency stop and Ctrl+\\ withdraws
the agent. The commands work from any terminal of the same user (docs/operators/daemon-policy.md).
"""

import argparse
import fcntl
import logging
import os
import random
import signal
import sys
import uuid
from pathlib import Path
from typing import Final

import anyio

from swairm_daemon.agent_socket import AgentSocket, AgentSocketError, socket_path
from swairm_daemon.config import ConfigError, Settings, connect_url, read_private_file, read_token
from swairm_daemon.control import LocalControl, Outbox
from swairm_daemon.link import Stopped, open_channel, run
from swairm_daemon.policy import Policy, load_policy
from swairm_daemon.setup import DEFAULT_ROOT, read_default_agent, read_server, run_setup
from swairm_daemon.tasks import Tasks
from swairm_daemon.transfer import Transfer, server_of
from swairm_daemon.workspace import WorkspaceError, Workspaces

CONFIG_DIR: Final = Path.home() / ".config" / "swairm"
STATE_DIR: Final = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
PID_FILE: Final = STATE_DIR / "swairm" / "daemon.pid"
AGENT_STATE: Final = STATE_DIR / "swairm"
# Next to the socket: what the agent's own container sees of the daemon.
DEFAULT_AGENT: Final = AGENT_STATE / "agent" / "default-agent"
# The emergency stop gives its report this long to reach the server, then exits anyway.
STOP_REPORT_SECONDS: Final = 2.0
WITHDRAW_REPORT_SECONDS: Final = 10.0
# Sending the work in progress of each task before a withdrawal ends the daemon.
WITHDRAW_WORK_SECONDS: Final = 120.0
OVERDUE_CHECK_SECONDS: Final = 30.0

EMERGENCY_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
COMMANDS: Final = {
    "stop": signal.SIGTERM,
    "withdraw": signal.SIGQUIT,
    "pause": signal.SIGUSR1,
    "resume": signal.SIGUSR2,
}

_log = logging.getLogger("swairm_daemon")


# --- PID file: how the local commands find the daemon ----------------------------------


def _is_daemon(pid: int) -> bool:
    """Whether ``pid`` runs ``swairm-daemon run`` as this user (command line on Linux)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError, PermissionError:
        return False  # gone, or another user's process
    cmdline = Path(f"/proc/{pid}/cmdline")
    if not cmdline.exists():
        return True
    args = cmdline.read_bytes().split(b"\0")
    entry = any(Path(os.fsdecode(arg)).name == "swairm-daemon" for arg in args)
    return (entry or b"swairm_daemon.cli" in args) and b"run" in args


def _held(path: Path) -> bool:
    """Whether a running daemon holds the lock on its PID file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _read_pid(path: Path) -> int | None:
    try:
        text = read_private_file(path, "PID file", 20).strip()
    except ConfigError:
        return None
    return int(text) if text.isdigit() else None


def _write_pid(path: Path) -> int:
    """Record this process in the PID file and lock it for the daemon's lifetime.

    Returns the open file descriptor, which holds the lock until the process exits:
    a stale file left by a crash is never locked, so no command trusts it.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ConfigError(f"The directory {path.parent} must be private to you: chmod 700 it.")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise ConfigError("A daemon is already running.") from None
    os.fchmod(fd, 0o600)
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def send_command(command: str, pid_file: Path = PID_FILE) -> str:
    """Send a local command to the running daemon; returns a message for the operator."""
    pid = _read_pid(pid_file)
    if pid is None or not _held(pid_file) or not _is_daemon(pid):
        raise ConfigError("No daemon is running.")
    os.kill(pid, COMMANDS[command])
    return f"Sent {command} to the daemon (process {pid})."


# --- Running the daemon ----------------------------------------------------------------


async def _flush(outbox: Outbox, timeout: float) -> None:
    """Give pending reports a chance to reach the server."""
    with anyio.move_on_after(timeout):
        while len(outbox):
            await anyio.sleep(0.05)


async def _watch_overdue(control: LocalControl) -> None:
    while True:
        await anyio.sleep(OVERDUE_CHECK_SECONDS)
        control.check_overdue()


async def _serve_agent(control: LocalControl, tasks: Tasks, state: Path) -> None:
    try:
        await AgentSocket(control, tasks).run(state)
    except (AgentSocketError, OSError) as error:
        _log.error("The agent socket cannot be served (%s): no tool will be served.", error)


async def supervise(
    settings: Settings,
    control: LocalControl,
    tasks: Tasks | None = None,
    agent_state: Path | None = None,
) -> None:
    """Run the connection, the overdue timer, the tasks and the local commands until a stop."""
    signals = (*EMERGENCY_SIGNALS, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2)
    with anyio.open_signal_receiver(*signals) as received:
        async with anyio.create_task_group() as group:
            group.start_soon(
                run,
                settings,
                open_channel,
                anyio.sleep,
                random.random,
                control.outbox,
                tasks.on_offer if tasks is not None else None,
                tasks.on_wake if tasks is not None else None,
                control.presence,
            )
            group.start_soon(_watch_overdue, control)
            if tasks is not None and control.policy is not None:
                group.start_soon(tasks.run_offers)
                if agent_state is not None:
                    group.start_soon(_serve_agent, control, tasks, agent_state)
                group.start_soon(
                    tasks.run_work_in_progress, control.policy.work_in_progress_minutes
                )
            async for signum in received:
                if signum in EMERGENCY_SIGNALS:
                    control.emergency_stop()
                    _log.warning("Emergency stop: every tool is cut, task workspaces abandoned.")
                    await _flush(control.outbox, STOP_REPORT_SECONDS)
                    break
                if signum == signal.SIGQUIT:
                    control.withdraw()
                    if tasks is not None:
                        await tasks.send_withdrawn(WITHDRAW_WORK_SECONDS)
                    control.withdrawal_done()
                    _log.info("Withdrawn: work in progress sent, no more tasks.")
                    await _flush(control.outbox, WITHDRAW_REPORT_SECONDS)
                    break
                if signum == signal.SIGUSR1:
                    control.pause()
                    _log.info("Paused: no new task; tasks in progress go on.")
                elif signum == signal.SIGUSR2:
                    control.resume()
                    _log.info("Resumed.")
            group.cancel_scope.cancel()


def local_control(
    policy: Policy | None,
    transfer: Transfer,
    home: Path | None = None,
    state: Path | None = None,
) -> tuple[LocalControl, Tasks | None]:
    """The local control and the task manager, wired together: the emergency stop
    abandons the task workspaces, the withdrawal sends their work first.

    A workspace root that is unsafe to use fails closed, like an invalid policy.
    """
    if policy is None:
        return LocalControl(None), None
    workspaces = Workspaces(
        Path(policy.workspace_root),
        state=state or STATE_DIR / "swairm" / "tasks",
        home=home or Path.home(),
    )
    try:
        workspaces.check()
    except WorkspaceError as error:
        _log.error("%s: no tool will be served until it is fixed.", error)
        return LocalControl(None), None
    control = LocalControl(policy, abandon_workspace=workspaces.abandon, cut_transfers=transfer.cut)
    tasks = Tasks(control, workspaces, transfer)
    control.send_work_in_progress = tasks.mark_withdrawn
    return control, tasks


def _run(args: argparse.Namespace) -> int:
    server = args.server or read_server(CONFIG_DIR)
    settings = Settings(url=connect_url(server), token=read_token(args.token_file))
    try:
        policy = load_policy(args.policy)
    except ConfigError as error:
        # Fail closed: the daemon connects, but serves no tool and accepts no task.
        _log.error("%s No tool will be served until it is fixed.", error)
        policy = None
    if policy is not None and not policy.checklist_acknowledged:
        _log.error(
            "The isolation checklist is not acknowledged: no tool will be served"
            " (docs/operators/daemon-policy.md)."
        )
    host, port = server_of(settings.url)
    control, tasks = local_control(policy, Transfer(host, port, settings.token))
    lock = _write_pid(PID_FILE)
    try:
        anyio.run(supervise, settings, control, tasks, AGENT_STATE)
    except* Stopped as stopped:
        raise stopped.exceptions[0] from None
    finally:
        PID_FILE.unlink(missing_ok=True)
        os.close(lock)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swairm-daemon", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="ask for the settings and write them")
    setup.add_argument(
        "--workspace-root", default=DEFAULT_ROOT, help=f"tasks' directory ({DEFAULT_ROOT})"
    )
    start = commands.add_parser("run", help="connect to the server and serve the agent")
    start.add_argument(
        "--server", help="the server, as wss://host[:port]; by default, the one given to setup"
    )
    start.add_argument(
        "--token-file",
        type=Path,
        default=CONFIG_DIR / "daemon-token",
        help="file holding the daemon token, mode 600",
    )
    start.add_argument(
        "--policy", type=Path, default=CONFIG_DIR / "policy.toml", help="local policy, mode 600"
    )
    for name, help_text in (
        ("pause", "accept no new task; tasks in progress go on"),
        ("resume", "accept tasks again"),
        ("withdraw", "send work in progress, then serve nothing and exit"),
        ("stop", "emergency stop: cut every tool at once, abandon task workspaces, exit"),
    ):
        commands.add_parser(name, help=help_text)
    mcp = commands.add_parser("mcp", help="the agent's stdio MCP server, relaying to the daemon")
    mcp.add_argument(
        "--agent",
        type=uuid.UUID,
        metavar="PROJECT_AGENT_ID",
        help="serve this director or manager, listed in the policy's management_agents;"
        " by default, the one given to setup, if any",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "run":
            return _run(args)
        if args.command == "setup":
            run_setup(CONFIG_DIR, DEFAULT_AGENT, args.workspace_root)
            return 0
        if args.command == "mcp":
            # Imported here only: the MCP SDK's stack never loads in the daemon itself.
            from swairm_daemon import mcp_bridge

            agent = args.agent or read_default_agent(DEFAULT_AGENT)
            anyio.run(mcp_bridge.run_bridge, socket_path(AGENT_STATE), agent)
            return 0
        print(send_command(args.command))
    except EOFError, KeyboardInterrupt:
        print("\nswairm-daemon: interrupted.", file=sys.stderr)
        return 1
    except (ConfigError, Stopped) as error:
        print(f"swairm-daemon: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
