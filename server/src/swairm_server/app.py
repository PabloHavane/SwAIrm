"""FastAPI application of the SwAIrm coordination server."""

from fastapi import FastAPI


def create_app() -> FastAPI:
    """Build the server application.

    The interactive API docs and the OpenAPI schema are disabled: they are not needed
    to run the server, and every exposed route widens the attack surface.
    """
    app = FastAPI(title="SwAIrm", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness check used by Docker Compose and CI."""
        return {"status": "ok"}

    return app


app = create_app()
