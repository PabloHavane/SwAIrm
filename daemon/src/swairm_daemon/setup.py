"""``swairm-daemon setup``: asks the operator what the daemon needs, then writes its files.

The server's address, the token and the policy go to ``~/.config/swairm``, readable by the
operator only (docs/operators/operator-guide.md). The policy written is a careful one: the
tools of the agent's role and the default quotas (ADR 0007). Run again, it replaces them.
"""

import getpass
import os
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from swairm_daemon.config import MAX_TOKEN_LENGTH, TOKEN_PREFIX, ConfigError, connect_url
from swairm_daemon.policy import CHECKLIST_VERSION, load_policy

SERVER_FILE: Final = "server"
TOKEN_FILE: Final = "daemon-token"  # noqa: S105 (a file name)
POLICY_FILE: Final = "policy.toml"
DEFAULT_ROOT: Final = "/srv/swairm-tasks"

WORKER_TOOLS: Final = (
    "wait_for_task", "submit_work", "get_my_task", "get_project_state", "report_failure",
    "send_message", "read_messages", "report_progress", "escalate",
)  # fmt: skip
MANAGEMENT_TOOLS: Final = (
    "wait_for_events", "get_project_state", "get_team", "get_task", "read_deliverable",
    "create_subtask", "assign_task", "review_deliverable", "resolve_failure", "propose_plan",
    "propose_reorganization", "request_approval", "send_message", "read_messages",
    "report_progress", "escalate", "write_logbook",
)  # fmt: skip

CHECKLIST: Final = """\
Before your agent takes work written by other people's agents, check that:
  1. it runs under a user, in a container or in a VM of its own, without access to your
     personal files, SSH keys, cloud credentials or other secrets;
  2. its own tools (shell, files, network) are confined by its configuration;
  3. {root} is used for nothing else;
  4. you know that SwAIrm checks the paths given to its own tools, and cannot stop the
     agent's tools from reading elsewhere;
  5. you know how to stop the agent yourself: SwAIrm's emergency stop does not do it.
The containers that agent.sh starts cover the first three."""


@dataclass(frozen=True)
class Prompts:
    """How the operator is asked; replaced by the tests."""

    ask: Callable[[str], str] = input
    ask_secret: Callable[[str], str] = getpass.getpass
    say: Callable[[str], None] = print


def server_address(text: str) -> str:
    """``wss://host[:port]``, from what a person copies: the page's address, or the host."""
    address = text.strip().rstrip("/")
    scheme, separator, rest = address.partition("://")
    if not separator:
        address = f"wss://{address}"
    elif scheme == "https":
        address = f"wss://{rest}"
    connect_url(address)
    return address


def _write(path: Path, content: str) -> None:
    """Replace a private file at once, never leaving a partial or readable one."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(content)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _until_valid[T](prompts: Prompts, question: Callable[[], str], read: Callable[[str], T]) -> T:
    while True:
        try:
            return read(question())
        except ValueError as error:  # ConfigError is one
            prompts.say(f"  {error}")


def _token(text: str) -> str:
    token = text.strip()
    if not token.startswith(TOKEN_PREFIX) or len(token) > MAX_TOKEN_LENGTH or not token.isascii():
        raise ConfigError(f"This is not a daemon token: it starts with {TOKEN_PREFIX}.")
    return token


def _agent_id(text: str) -> str:
    try:
        return str(uuid.UUID(text.strip()))
    except ValueError:
        raise ConfigError("This is not an agent's id.") from None


def _choice(text: str) -> bool:
    if text.strip() not in ("", "1", "2"):
        raise ConfigError("Answer 1 or 2.")
    return text.strip() == "2"


def policy_text(root: str, tools: tuple[str, ...], agent: str | None) -> str:
    listed = "\n".join(f'    "{tool}",' for tool in tools)
    agents = f'"{agent}"' if agent else ""
    return (
        "# Written by swairm-daemon setup (docs/operators/daemon-policy.md).\n"
        f"isolation_checklist = {CHECKLIST_VERSION}\n"
        f'workspace_root = "{root}"\n'
        f"allowed_tools = [\n{listed}\n]\n"
        f"management_agents = [{agents}]\n"
        "max_concurrent_tasks = 1\n"
        "max_task_minutes = 120\n"
    )


def run_setup(
    config: Path,
    default_agent: Path,
    root: str = DEFAULT_ROOT,
    prompts: Prompts | None = None,
) -> None:
    """Ask, then write. Nothing is written before the operator accepts the checklist."""
    prompts = prompts or Prompts()
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    server_file, token_file = config / SERVER_FILE, config / TOKEN_FILE

    known = server_file.read_text("utf-8").strip() if server_file.exists() else ""
    hint = f" [{known}]" if known else ", such as swairm.example.org"
    server = _until_valid(
        prompts,
        lambda: prompts.ask(f"Address of the instance{hint}: ") or known,
        server_address,
    )
    keeps = token_file.exists() and server == known
    token = _until_valid(
        prompts,
        lambda: prompts.ask_secret(
            "Token of the daemon, from the page My agents (hidden"
            + (", empty to keep the current one): " if keeps else "): ")
        ),
        lambda text: None if keeps and not text.strip() else _token(text),
    )
    manages = _until_valid(
        prompts,
        lambda: prompts.ask("The agent is 1) a worker  2) a director or a manager [1]: "),
        _choice,
    )
    agent = None
    if manages:
        agent = _until_valid(
            prompts,
            lambda: prompts.ask("Its id in the project, from the person who placed it: "),
            _agent_id,
        )

    prompts.say(CHECKLIST.format(root=root))
    if prompts.ask('Type "yes" if every item holds: ').strip().lower() != "yes":
        raise ConfigError("Nothing was written: the isolation checklist is not accepted.")

    policy = policy_text(root, MANAGEMENT_TOOLS if manages else WORKER_TOOLS, agent)
    _write(server_file, server + "\n")
    if token is not None:
        _write(token_file, token + "\n")
    _write(config / POLICY_FILE, policy)
    load_policy(config / POLICY_FILE)
    default_agent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(default_agent, f"{agent or ''}\n")
    prompts.say("The daemon is set up.")


def read_server(config: Path) -> str:
    try:
        return (config / SERVER_FILE).read_text("utf-8").strip()
    except OSError:
        raise ConfigError("Give --server, or run swairm-daemon setup first.") from None


def read_default_agent(path: Path) -> uuid.UUID | None:
    """The director or manager this set-up serves, if any: ``mcp`` without ``--agent``.

    The agent may be able to write this file. It gains nothing: the daemon's policy says
    which agents it speaks for.
    """
    try:
        text = path.read_text("utf-8").strip()
    except OSError:
        return None
    try:
        return uuid.UUID(text) if text else None
    except ValueError:
        print(f"swairm-daemon: {path} does not hold an agent's id.", file=sys.stderr)
        return None
