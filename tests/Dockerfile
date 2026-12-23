# syntax=docker/dockerfile:1
# Test runner image for compose.test.yml. Build context: the repository root.
# Only the locked dependencies (dev group included) are baked in; the sources are
# mounted read-only at run time, so the image never holds a secret or the Git history.

FROM python:3.14.11-slim-trixie@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
COPY --from=ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /build

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=server/pyproject.toml,target=server/pyproject.toml \
    --mount=type=bind,source=daemon/pyproject.toml,target=daemon/pyproject.toml \
    --mount=type=bind,source=shared/pyproject.toml,target=shared/pyproject.toml \
    uv sync --locked --all-packages --no-install-workspace

# Git, for the forge connector's tests.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 swairm \
    && useradd --system --uid 10001 --gid swairm --no-create-home --shell /usr/sbin/nologin swairm
# The workspace packages come from the mounted sources, not from an install.
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH="/app/server/src:/app/shared/src:/app/daemon/src" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
USER 10001:10001
