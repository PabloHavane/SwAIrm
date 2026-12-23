"""FastAPI application of the SwAIrm coordination server."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.routing import Route

from swairm_server import (
    agent_tools,
    agents,
    approvals,
    bundles,
    connector,
    controls,
    daemon_link,
    daemons,
    dashboard,
    deliveries,
    escalations,
    messaging,
    pages,
    projects,
)
from swairm_server.auth import AuthSettings, Limiters, build_router, install_protections
from swairm_server.body_limits import BodyLimits
from swairm_server.client_share import ClientShare
from swairm_server.db.setup import alembic_config, check_server_role, latest_revision
from swairm_server.task_lifecycle import OfferBook
from swairm_shared.protocol import MCP_PATH


def create_app(
    database_url: str | None = None,
    settings: AuthSettings | None = None,
    bundle_store: bundles.BundleStore | None = None,
    connect_forge: connector.Factory = connector.from_env,
) -> FastAPI:
    """Build the server application.

    At startup the server connects with ``database_url``, else SWAIRM_DATABASE_URL,
    and refuses to start without one, or if its database role has more rights than
    it needs (docs/hosting/database-roles.md). Authentication settings come from ``settings``,
    else from the environment (docs/internals/authentication.md); an invalid value stops the server.
    Git bundles are kept in ``bundle_store``, else in SWAIRM_BUNDLE_DIR; without one,
    the bundle routes answer 503 (docs/internals/daemon-protocol.md). The forge connector comes from
    ``connect_forge``, by default configured by the environment (docs/hosting/forge.md).

    The interactive API docs and the OpenAPI schema are disabled: they are not needed
    to run the server, and every exposed route widens the attack surface.
    """

    store = bundle_store or bundles.BundleStore.from_env()
    auth_settings = settings or AuthSettings.from_env()
    limiters = Limiters.from_settings(auth_settings)
    mcp_endpoint = agent_tools.McpEndpoint(limiters)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if store is not None:
            store.prepare()
        url = database_url or os.environ.get("SWAIRM_DATABASE_URL")
        if not url:
            raise RuntimeError("Set SWAIRM_DATABASE_URL: the server needs its database.")
        # Checks made after waiting for a lock (``lock_chain``) must see what was committed
        # meanwhile, whatever the database's default isolation level.
        engine = create_engine(url, pool_pre_ping=True, isolation_level="READ COMMITTED")
        try:
            expected = latest_revision(alembic_config(url))
            with engine.connect() as connection:
                check_server_role(connection, expected)
            app.state.sessions = sessionmaker(engine)
            forge_connector = connect_forge(app.state.sessions, store)
            if forge_connector is not None:
                forge_connector.start()
            try:
                async with mcp_endpoint.running():
                    yield
            finally:
                if forge_connector is not None:
                    await anyio.to_thread.run_sync(forge_connector.stop)
        finally:
            engine.dispose()

    app = FastAPI(
        title="SwAIrm", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )

    install_protections(app, limiters)
    app.add_middleware(ClientShare)
    # Added last, so it wraps everything else that may read a body, or refuse one unread.
    app.add_middleware(BodyLimits)
    app.state.limiters = limiters
    app.include_router(build_router(auth_settings, limiters))
    app.state.live_connections = daemons.LiveConnections()
    app.state.offer_book = OfferBook()
    app.include_router(daemons.build_router())
    app.include_router(controls.build_router())
    app.include_router(daemon_link.build_router())
    app.include_router(bundles.build_router(store, limiters))
    app.include_router(deliveries.build_router())
    app.include_router(projects.build_router())
    app.include_router(agents.build_router())
    app.include_router(approvals.build_router())
    app.include_router(messaging.build_router())
    app.include_router(escalations.build_router())
    app.include_router(dashboard.build_router())
    app.include_router(pages.build_router())
    # The agents' MCP tools, relayed by daemons (docs/internals/server-tools.md).
    app.router.routes.append(Route(MCP_PATH, mcp_endpoint, methods=["POST"]))

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness check used by Docker Compose and CI."""
        return {"status": "ok"}

    return app


app = create_app()
