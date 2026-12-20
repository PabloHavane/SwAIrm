"""Alembic environment: runs the migrations online against SWAIRM_DATABASE_URL."""

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from swairm_server.db.models import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def database_url() -> str:
    """The URL set by the caller, else SWAIRM_DATABASE_URL; refuse to guess one."""
    url = config.attributes.get("database_url") or os.environ.get("SWAIRM_DATABASE_URL")
    if not url:
        raise RuntimeError("Set SWAIRM_DATABASE_URL to the database to migrate.")
    return str(url)


def run_migrations_online() -> None:
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("Offline (SQL script) mode is not supported.")
run_migrations_online()
