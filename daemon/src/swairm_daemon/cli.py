"""``swairm-daemon``: run this machine's daemon, and control it locally.

    swairm-daemon run --server wss://swairm.example.org [--token-file PATH] [--policy PATH]
    swairm-daemon pause | resume | withdraw | stop

In the terminal running the daemon, Ctrl+C is the emergency stop and Ctrl+\\ withdraws
the agent. The commands work from any terminal of the same user (docs/daemon-policy.md).
"""

import argparse
import logging
import os
import random
import signal
import sys
from pathlib import Path
from typing import Final

import anyio

from swairm_daemon.config import ConfigError, Settings, connect_url, read_private_file, read_token
from swairm_daemon.control import LocalControl, Outbox
from swairm_daemon.link import Stopped, open_channel, run
from swairm_daemon.policy import load_policy

CONFIG_DIR: Final = Path.home() / ".config" / "swairm"
STATE_DIR: Final = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
PID_FILE: Final = STATE_DIR / "swairm" / "daemon.pid"
# The emergency stop gives its report this long to reach the server, then exits anyway.
STOP_REPORT_SECONDS: Final = 2.0
WITHDRAW_REPORT_SECONDS: Final = 10.0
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
    """Whether ``pid`` is a running daemon of this user (on Linux, by its command line)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # another user's process
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.exists():
        return b"swairm" in cmdline.read_bytes()
    return True


def _read_pid(path: Path) -> int | None:
    try:
        text = read_private_file(path, "PID file", 20).strip()
    except ConfigError:
        return None
    return int(text) if text.isdigit() else None


def _write_pid(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ConfigError(f"The directory {path.parent} must be private to you: chmod 700 it.")
    pid = _read_pid(path)
    if pid is not None and pid != os.getpid() and _is_daemon(pid):
        raise ConfigError(f"A daemon is already running (process {pid}).")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(f"{os.getpid()}\n")


def send_command(command: str, pid_file: Path = PID_FILE) -> str:
    """Send a local command to the running daemon; returns a message for the operator."""
    pid = _read_pid(pid_file)
    if pid is None or not _is_daemon(pid):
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


async def supervise(settings: Settings, control: LocalControl) -> None:
    """Run the connection, the overdue timer and the local commands until a stop."""
    signals = (*EMERGENCY_SIGNALS, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2)
    with anyio.open_signal_receiver(*signals) as received:
        async with anyio.create_task_group() as group:
            group.start_soon(
                run, settings, open_channel, anyio.sleep, random.random, control.outbox
            )
            group.start_soon(_watch_overdue, control)
            async for signum in received:
                if signum in EMERGENCY_SIGNALS:
                    control.emergency_stop()
                    _log.warning("Emergency stop: every tool is cut, task workspaces abandoned.")
                    await _flush(control.outbox, STOP_REPORT_SECONDS)
                    break
                if signum == signal.SIGQUIT:
                    control.withdraw()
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


def _run(args: argparse.Namespace) -> int:
    settings = Settings(url=connect_url(args.server), token=read_token(args.token_file))
    try:
        policy = load_policy(args.policy)
    except ConfigError as error:
        # Fail closed: the daemon connects, but serves no tool and accepts no task.
        _log.error("%s No tool will be served until it is fixed.", error)
        policy = None
    if policy is not None and not policy.checklist_acknowledged:
        _log.error(
            "The isolation checklist is not acknowledged: no tool will be served"
            " (docs/daemon-policy.md)."
        )
    _write_pid(PID_FILE)
    try:
        anyio.run(supervise, settings, LocalControl(policy))
    except* Stopped as stopped:
        raise stopped.exceptions[0] from None
    finally:
        if _read_pid(PID_FILE) == os.getpid():
            PID_FILE.unlink(missing_ok=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swairm-daemon", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("run", help="connect to the server and serve the agent")
    start.add_argument("--server", required=True, help="the server, as wss://host[:port]")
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
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "run":
            return _run(args)
        print(send_command(args.command))
    except (ConfigError, Stopped) as error:
        print(f"swairm-daemon: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
