# syntax=docker/dockerfile:1
# The operator's side of SwAIrm: the daemon, the agent and the agent's way out to the network
# (docs/operators/containers.md). Build context: the repository root.
# Images and downloads are pinned by digest.
ARG TARGETARCH

FROM python:3.14.11-slim-trixie@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0
WORKDIR /app
COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package swairm-daemon

FROM python:3.14.11-slim-trixie@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS base
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
# One user for the daemon and the agent: the daemon's socket accepts its own user only. The
# directories below become volumes, which take their owner and mode from here.
RUN groupadd --gid 10011 swairm \
    && useradd --uid 10011 --gid swairm --create-home --shell /bin/bash swairm \
    && install -d -o swairm -g swairm -m 700 /home/swairm /srv/swairm-tasks \
        /home/swairm/.config /home/swairm/.config/swairm \
        /home/swairm/.local /home/swairm/.local/state /home/swairm/.local/state/swairm \
        /home/swairm/.local/state/swairm/agent
# Owned by root: neither the daemon nor the agent can change this code.
COPY --from=builder /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:${PATH}" \
    HOME=/home/swairm \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10011:10011
WORKDIR /srv/swairm-tasks

FROM base AS daemon
# The daemon then refuses an agent that runs in this container, next to its token.
ENV SWAIRM_CONTAINED=1
# "docker compose stop" withdraws the agent, which sends its work first. The emergency stop
# is a command of its own.
STOPSIGNAL SIGQUIT
ENTRYPOINT ["swairm-daemon"]
CMD ["run"]

# Claude Code, from Anthropic's signed release manifest. To update: check the signature of
# the version's manifest, then copy its checksums (docs/operators/containers.md).
FROM scratch AS claude-amd64
ADD --chmod=755 --checksum=sha256:8bc94a846d365351c589c3e249b3c15de0f4fa7b17e32b903ad137d9cfdfa2fa https://downloads.claude.ai/claude-code-releases/2.1.352/linux-x64/claude /claude
FROM scratch AS claude-arm64
ADD --chmod=755 --checksum=sha256:c8cb45c2b0d99c8ff8c8d5c82bee3164a367da500de74635afb656278edf8588 https://downloads.claude.ai/claude-code-releases/2.1.352/linux-arm64/claude /claude
FROM claude-${TARGETARCH} AS claude

FROM base AS agent
USER root
# Debian packages that the project's tasks need, chosen by the operator (operator/.env).
ARG EXTRA_PACKAGES=""
# Unquoted on purpose: a list of names.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl less procps ripgrep ${EXTRA_PACKAGES} \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 /uv /uvx /usr/local/bin/
COPY --from=claude /claude /usr/local/bin/claude
# Read from here whatever the agent writes in its home directory, and owned by root.
COPY operator/agent/managed-settings.json operator/agent/managed-mcp.json /etc/claude-code/
COPY operator/agent/worker.md operator/agent/manager.md /usr/local/share/swairm/
COPY --chmod=755 operator/agent/start.sh /usr/local/bin/swairm-agent
ENV CLAUDE_CONFIG_DIR=/home/swairm/.claude
USER 10011:10011
CMD ["swairm-agent"]

FROM python:3.14.11-slim-trixie@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS egress
RUN apt-get update \
    && apt-get install -y --no-install-recommends squid \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10012 egress \
    && useradd --uid 10012 --gid egress --no-create-home --shell /usr/sbin/nologin egress
COPY operator/egress/squid.conf /etc/swairm/squid.conf
COPY --chmod=755 operator/egress/start.sh /usr/local/bin/swairm-egress
USER 10012:10012
CMD ["swairm-egress"]
