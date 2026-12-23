"""The operator's local policy: a TOML file only they can edit, which the server cannot override.

Example ``~/.config/swairm/policy.toml`` (mode 600)::

    isolation_checklist = 1
    workspace_root = "/srv/swairm-tasks"
    allowed_tools = ["wait_for_task", "submit_work"]
    max_concurrent_tasks = 1
    max_task_minutes = 120
    work_in_progress_minutes = 15

Fail closed: a missing, unreadable or invalid policy, or an isolation checklist that
is not acknowledged in its current version, means the daemon serves no tool and
accepts no task (docs/operators/daemon-policy.md).
"""

import tomllib
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from swairm_daemon.config import ConfigError, read_private_file
from swairm_shared.protocol import MAX_TASK_MINUTES, TOOL_NAME_PATTERN

# Raised whenever the isolation checklist in docs/operators/daemon-policy.md changes, so that
# operators acknowledge the new one.
CHECKLIST_VERSION: Final = 1
MAX_POLICY_CHARS: Final = 64 * 1024

# An agent's id in a project (project_agent), as the web interface and the API give it.
AgentId = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]
ToolName = Annotated[str, Field(pattern=TOOL_NAME_PATTERN)]


class Policy(BaseModel):
    """The policy as read; the defaults are those of ADR 0007, the safe ones."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    isolation_checklist: int | None = None
    workspace_root: str
    allowed_tools: frozenset[ToolName] = Field(default=frozenset(), max_length=100)
    # The directors and managers this daemon speaks for (ADR 0013). None by default.
    management_agents: frozenset[AgentId] = Field(default=frozenset(), max_length=32)
    max_concurrent_tasks: int = Field(default=1, ge=1, le=32)
    max_task_minutes: int = Field(default=120, ge=1, le=MAX_TASK_MINUTES)
    work_in_progress_minutes: int = Field(default=15, ge=1, le=120)

    @field_validator("allowed_tools", "management_agents", mode="before")
    @classmethod
    def _as_set(cls, value: object) -> object:
        if isinstance(value, list):
            if not all(isinstance(item, str) for item in value):
                raise ValueError("a list of strings is expected")
            if len(set(value)) != len(value):
                raise ValueError("an entry is listed twice")
            return frozenset(value)
        return value

    @field_validator("workspace_root")
    @classmethod
    def _absolute_clean_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts or str(path) != value.rstrip("/"):
            raise ValueError("workspace_root must be an absolute path, without '..'")
        if len(path.parts) < 2:
            raise ValueError("workspace_root cannot be the root directory")
        return str(path)

    @property
    def checklist_acknowledged(self) -> bool:
        return self.isolation_checklist == CHECKLIST_VERSION

    @property
    def max_task_duration(self) -> timedelta:
        return timedelta(minutes=self.max_task_minutes)

    @property
    def work_in_progress_interval(self) -> timedelta:
        return timedelta(minutes=self.work_in_progress_minutes)


def load_policy(path: Path) -> Policy:
    """Read and validate the policy file; raises ``ConfigError`` on any problem."""
    text = read_private_file(path, "policy file", MAX_POLICY_CHARS)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"The policy file {path} is not valid TOML: {error}.") from None
    try:
        return Policy.model_validate(data)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'policy'}: {item['msg']}"
            for item in error.errors()
        )
        raise ConfigError(f"The policy file {path} is invalid: {problems}.") from None
