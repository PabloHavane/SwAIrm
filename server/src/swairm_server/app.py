"""FastAPI application of the SwAIrm coordination server."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from swairm_server.db.setup import alembic_config, check_server_role, latest_revision


def create_app(database_url: str | None = None) -> FastAPI:
    """Build the server application.

    At startup the server connects with ``database_url``, else SWAIRM_DATABASE_URL,
    and refuses to start without one, or if its database role has more rights than
    it needs (docs/database-roles.md).

    The interactive API docs and the OpenAPI schema are disabled: they are not needed
    to run the server, and every exposed route widens the attack surface.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        url = database_url or os.environ.get("SWAIRM_DATABASE_URL")
        if not url:
            raise RuntimeError("Set SWAIRM_DATABASE_URL: the server needs its database.")
        engine = create_engine(url, pool_pre_ping=True)
        try:
            expected = latest_revision(alembic_config(url))
            with engine.connect() as connection:
                check_server_role(connection, expected)
            app.state.sessions = sessionmaker(engine)
            yield
        finally:
            engine.dispose()

    app = FastAPI(
        title="SwAIrm", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness check used by Docker Compose and CI."""
        return {"status": "ok"}

    return app


app = create_app()
