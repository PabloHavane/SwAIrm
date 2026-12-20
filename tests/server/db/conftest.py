"""Fixtures for tests against a development PostgreSQL database.

These tests run through compose.test.yml (docs/development.md). Without
SWAIRM_TEST_DATABASE_URL they are skipped, unless SWAIRM_REQUIRE_DB is set,
as in compose.test.yml and CI: then a missing database fails the run.
Never point SWAIRM_TEST_DATABASE_URL at a real instance: the tests drop every table.
Every test module here sets ``pytestmark = pytest.mark.db``.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, make_url, pool, text
from sqlalchemy.orm import Session

from swairm_server.db.setup import SERVER_ROLE, setup_database

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("SWAIRM_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SWAIRM_REQUIRE_DB"):
            pytest.fail("SWAIRM_REQUIRE_DB is set but SWAIRM_TEST_DATABASE_URL is not.")
        pytest.skip("No development database: run compose.test.yml (docs/development.md).")
    # The tests drop every table: refuse a database not named as a test one.
    name = make_url(url).database
    if not name or not name.endswith("_test"):
        pytest.fail("SWAIRM_TEST_DATABASE_URL must name a database ending in _test.")
    return url


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["database_url"] = database_url
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture(scope="session")
def engine(database_url: str) -> Iterator[Engine]:
    engine = create_engine(database_url, poolclass=pool.NullPool)
    yield engine
    engine.dispose()


@pytest.fixture
def migrated(alembic_config: Config) -> Iterator[None]:
    """A database at the latest revision, emptied again afterwards."""
    command.upgrade(alembic_config, "head")
    yield
    command.downgrade(alembic_config, "base")


@pytest.fixture
def session(engine: Engine, migrated: None) -> Iterator[Session]:
    with Session(engine) as session:
        yield session
        session.rollback()


SERVER_PASSWORD = "server-test-only-password-0123456789"  # noqa: S105 (test database only)


@pytest.fixture
def server_url(database_url: str, engine: Engine, alembic_config: Config) -> Iterator[str]:
    """A migrated database with the server's role; returns the role's URL."""
    setup_database(database_url, SERVER_PASSWORD)
    url = make_url(database_url).set(username=SERVER_ROLE, password=SERVER_PASSWORD)
    yield url.render_as_string(hide_password=False)
    with engine.begin() as connection:
        connection.execute(text(f"DROP OWNED BY {SERVER_ROLE}"))
        connection.execute(text(f"DROP ROLE {SERVER_ROLE}"))
    command.downgrade(alembic_config, "base")
