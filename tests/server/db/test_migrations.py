"""The migrations go up and down cleanly and build exactly the declared schema."""

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, inspect

from swairm_server.db.models import Base

pytestmark = pytest.mark.db

TABLES = {
    "operator",
    "operator_session",
    "daemon",
    "agent",
    "project",
    "membership",
    "project_agent",
    "task",
    "task_dependency",
    "message",
    "approval",
    "wake_request",
    "forge_repository",
    "delivery",
    "audit_event",
}


def tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def test_upgrade_downgrade_upgrade(alembic_config: Config, engine: Engine) -> None:
    command.downgrade(alembic_config, "base")
    assert tables(engine) == set()

    command.upgrade(alembic_config, "head")
    assert tables(engine) == TABLES

    command.downgrade(alembic_config, "base")
    assert tables(engine) == set()

    command.upgrade(alembic_config, "head")
    assert tables(engine) == TABLES
    command.downgrade(alembic_config, "base")


def test_migrations_match_the_models(engine: Engine, migrated: None) -> None:
    with engine.connect() as connection:
        context = MigrationContext.configure(connection)
        differences = compare_metadata(context, Base.metadata)

    assert differences == []
