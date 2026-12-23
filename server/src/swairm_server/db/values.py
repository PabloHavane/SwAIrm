"""Allowed values of the enumerated columns (docs/concepts/data-model.md, Values).

Stored as text with a CHECK constraint (ADR 0009). Keep these tuples, the
migrations and docs/concepts/data-model.md in step: a test compares them.
"""

from typing import Final

MEMBERSHIP_ROLES: Final = ("owner", "maintainer", "developer", "observer")
AGENT_ROLES: Final = ("director", "manager", "worker")
AGENT_STATUSES: Final = ("online", "offline", "paused", "stopped")
# What a daemon says of its agents, and what their operator asks for on the server.
DAEMON_REPORTS: Final = ("online", "paused", "stopped")
DAEMON_HOLDS: Final = ("none", "paused", "withdrawn", "stopped")
PROJECT_STATUSES: Final = ("active", "standby", "archived")
# Who directs the project now (docs/coordination/direction.md).
DIRECTIONS: Final = ("director", "interim", "none")
WORKSPACE_TYPES: Final = ("git",)
TASK_STATUSES: Final = (
    "created",
    "ready",
    "assigned",
    "in_progress",
    "in_review",
    "awaiting_approval",
    "merging",
    "done",
    "failed",
    "cancelled",
)
MESSAGE_CHANNELS: Final = ("logbook", "team", "direct")
APPROVAL_KINDS: Final = ("plan", "reorganization", "merge_main", "sensitive_action")
# cancelled: by the server, when the agent that asked was stopped (ADR 0006).
APPROVAL_DECISIONS: Final = ("pending", "approved", "rejected", "cancelled")
# Sensitive-action rules a deliverable can match (docs/security.md, ADR 0006).
SENSITIVE_RULES: Final = (
    "S1",
    "S2",
    "S3",
    "S4",
    "S5",
    "S6",
    "S7",
    "S8",
    "S9",
    "large_diff",
    "flag",
)
# How far a failing task climbed (ADR 0007); it never goes down.
TASK_ESCALATIONS: Final = ("none", "superior", "human")
# Where a task's work stands between its bundle and the forge (docs/hosting/forge.md).
DELIVERY_STATUSES: Final = (
    "received",
    "sending",
    "checked",
    "merging",
    "merged",
    "refused",
)
FORGES: Final = ("github",)
MERGE_METHODS: Final = ("merge", "squash", "rebase")
WAKE_KINDS: Final = ("progress", "escalation", "event")
AUDIT_ACTOR_TYPES: Final = ("operator", "agent", "system")


def sql_in(column: str, values: tuple[str, ...]) -> str:
    """CHECK clause restricting ``column`` to ``values`` (fixed literals only)."""
    quoted = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({quoted})"
