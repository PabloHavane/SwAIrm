# Development

How to set up the repository, run the checks, and start a local instance. Tooling and layout are decided in [ADR 0002](decisions/0002-tooling-and-repository-layout.md).

## Requirements

- [uv](https://docs.astral.sh/uv/) (it installs Python 3.14 if needed, from `.python-version`)
- Docker with Docker Compose, for a local instance

## Layout

```
pyproject.toml    workspace root: tool configuration and dev dependencies (no package)
uv.lock           every dependency of every package, pinned
server/           swairm-server: FastAPI API, WebSockets, MCP server, business logic
daemon/           swairm-daemon: runs on operators' machines
shared/           swairm-shared: server ↔ daemon protocol schemas and messages
web/              templates, JavaScript and CSS of the web interface
migrations/       Alembic migrations
tests/            one subdirectory per package
compose.yml
```

Package boundaries: `swairm_daemon` may import `swairm_shared` only, and `swairm_shared` imports neither of the others. Ruff's banned imports (`TID251`) and `tests/test_package_boundaries.py` both enforce it, since uv does not.

## Checks

```sh
uv sync --locked          # install every package and the dev tools; fails if uv.lock is stale
uv run ruff check         # lint, including security rules (S)
uv run ruff format        # format (CI runs it with --check)
uv run mypy               # strict type checking
uv run pytest             # tests
```

To add a dependency: `uv add --package swairm-server <name>` (or `--dev` for a tool), then commit `uv.lock`.

## Local instance

```sh
cp .env.example .env      # then set POSTGRES_PASSWORD to a long random value
docker compose up --build --wait
curl http://127.0.0.1:8000/health
docker compose down       # add --volumes to delete the database
```

- Compose refuses to start without `POSTGRES_PASSWORD`. Never commit `.env`.
- Both containers run as non-root users, with all capabilities dropped and `no-new-privileges`; the server's filesystem is read-only.
- PostgreSQL is reachable only on the internal Compose network. The server listens on `127.0.0.1:8000` only.
- **TLS**: the local instance speaks plain HTTP on localhost. Before exposing an instance, put a TLS reverse proxy in front of it; the installation guide will describe it.

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and push to `develop` and `main`:

| Job | What it checks |
|---|---|
| `lint` | `uv sync --locked`, Ruff lint and format, mypy |
| `test` | pytest |
| `compose` | the stack starts with `docker compose up --wait` and `/health` answers |

The three jobs are required status checks on `develop` and `main`. The workflow token is read-only, checkouts keep no credentials, and actions and images are pinned by commit SHA or digest.

## Dependencies

Dependabot raises alerts and security-update pull requests only, for uv, GitHub Actions and the server's Docker image (`.github/dependabot.yml`). Version updates are done by hand. The PostgreSQL image in `compose.yml` is also updated by hand.
