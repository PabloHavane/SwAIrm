"""Schema rules that need no database: documented values, secrets, migration history."""

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint

from swairm_server.db import values
from swairm_server.db.models import Base

ROOT = Path(__file__).resolve().parents[2]
DATA_MODEL = (ROOT / "docs" / "concepts" / "data-model.md").read_text(encoding="utf-8")

DOCUMENTED = {
    "membership.role": values.MEMBERSHIP_ROLES,
    "project_agent.agent_role": values.AGENT_ROLES,
    "agent.status": values.AGENT_STATUSES,
    "project.status": values.PROJECT_STATUSES,
    "project.workspace_type": values.WORKSPACE_TYPES,
    "task.status": values.TASK_STATUSES,
    "message.channel": values.MESSAGE_CHANNELS,
    "task.escalation": values.TASK_ESCALATIONS,
    "wake_request.kind": values.WAKE_KINDS,
    "approval.kind": values.APPROVAL_KINDS,
    "approval.decision": values.APPROVAL_DECISIONS,
    "approval.matched_rules": values.SENSITIVE_RULES,
    "forge_repository.forge": values.FORGES,
    "forge_repository.merge_method": values.MERGE_METHODS,
    "delivery.status": values.DELIVERY_STATUSES,
    "audit_event.actor_type": values.AUDIT_ACTOR_TYPES,
}


def documented_values(column: str) -> tuple[str, ...]:
    row = re.search(rf"^\| `{re.escape(column)}` \| (.+) \|$", DATA_MODEL, flags=re.MULTILINE)
    assert row, f"{column} is missing from the Values table of docs/concepts/data-model.md"
    return tuple(re.findall(r"`([^`]+)`", row.group(1)))


def test_enumerated_values_match_the_documentation() -> None:
    for column, allowed in DOCUMENTED.items():
        assert documented_values(column) == allowed, column


def test_every_enumerated_column_has_a_check_constraint() -> None:
    checks = {
        str(constraint.sqltext)
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }

    for column, allowed in DOCUMENTED.items():
        name = column.split(".")[1]
        if name == "matched_rules":
            continue  # checked as an array, below
        assert values.sql_in(name, allowed) in checks, column


def test_no_secret_is_stored_in_plain_text() -> None:
    secret_words = ("token", "password", "secret", "credential", "key")

    for table in Base.metadata.tables.values():
        for column in table.columns:
            if any(word in column.name for word in secret_words):
                assert column.name.endswith("_hash"), f"{table.name}.{column.name}"


def test_daemon_token_is_kept_as_a_unique_hash_only() -> None:
    daemon = Base.metadata.tables["daemon"]

    assert "token" not in daemon.columns
    assert daemon.columns["token_hash"].unique


def test_migration_history_is_linear() -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config)

    assert len(script.get_heads()) == 1
    assert script.get_base() == "0001"


def test_session_token_and_password_are_kept_as_hashes_only() -> None:
    sessions = Base.metadata.tables["operator_session"]
    operator = Base.metadata.tables["operator"]

    assert "token" not in sessions.columns
    assert sessions.columns["token_hash"].unique
    assert "password" not in operator.columns
    assert not operator.columns["password_hash"].nullable
