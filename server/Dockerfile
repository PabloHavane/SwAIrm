# syntax=docker/dockerfile:1
# SwAIrm server image. Build context: the repository root.
# Base images are pinned by digest; Dependabot raises security updates.

FROM python:3.14.11-slim-trixie@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0
WORKDIR /app

# Dependencies first, for layer caching; only the server package and its dependencies.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=server/pyproject.toml,target=server/pyproject.toml \
    --mount=type=bind,source=daemon/pyproject.toml,target=daemon/pyproject.toml \
    --mount=type=bind,source=shared/pyproject.toml,target=shared/pyproject.toml \
    uv sync --locked --no-dev --no-editable --no-install-workspace --package swairm-server

COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package swairm-server

FROM python:3.14.11-slim-trixie@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
# Git, for the forge connector (docs/hosting/forge.md).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 swairm \
    && useradd --system --uid 10001 --gid swairm --no-create-home --shell /usr/sbin/nologin swairm \
    && install -d -o 10001 -g 10001 -m 700 /var/lib/swairm /var/lib/swairm/bundles \
        /var/lib/swairm/forge
# The virtual environment stays owned by root: the server cannot modify its own code.
COPY --from=builder /app/.venv /app/.venv
# Migrations, for swairm-db setup and the server's startup check of the schema revision.
COPY --from=builder /app/alembic.ini /app/alembic.ini
COPY --from=builder /app/migrations /app/migrations
# The web interface: static files, read at startup.
COPY --from=builder /app/web /app/web
WORKDIR /app
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
# Bounds on connections and on unfinished requests (docs/hosting/tls.md, "Connection limits").
CMD ["uvicorn", "swairm_server.app:app", "--host", "0.0.0.0", "--port", "8000", "--http", "h11", "--ws", "websockets-sansio", "--ws-max-size", "65536", "--limit-concurrency", "512", "--timeout-keep-alive", "5", "--h11-max-incomplete-event-size", "16384"]
