# 0002 — Tooling and repository layout

## Context

Issue #12: before the repository skeleton (#16) can be created, the project needs a Python version, a package manager, lint and format tools, a type checker, a test framework, a database migration tool and a repository layout. The options were compared against official documentation in December 2026:

- Python 3.15 was released on 2026-10-09; 3.14 is in bugfix support. Compiled dependencies (PostgreSQL drivers) may not ship 3.15 wheels yet.
- uv supports workspaces (several packages, one universal `uv.lock`) and fails on a stale lockfile with `--locked` / `uv lock --check`. uv cannot stop a workspace member from importing another member's dependencies.
- ty reached 1.0 on 2026-12-01 and shipped a breaking change in 1.4.0; mypy is mature and has an official Pydantic plugin.
- Alembic (1.18.x) is maintained, supports SQLAlchemy 2.1, and runs raw SQL through `op.execute`.

The daemon is installed on every operator's machine: it must not ship server code or server dependencies.

Sources:
[Python version status](https://devguide.python.org/versions/),
[uv workspaces](https://docs.astral.sh/uv/concepts/projects/workspaces),
[uv locking and syncing](https://docs.astral.sh/uv/concepts/projects/sync/),
[ty 1.0 release notes](https://newreleases.io/project/pypi/ty/release/1.0.0),
[Alembic changelog](https://alembic.sqlalchemy.org/en/latest/changelog.html).

## Decision

| Topic | Choice |
|---|---|
| Python | 3.14 (single `requires-python` for the workspace) |
| Package manager | uv, as a workspace; `uv.lock` committed; CI uses `--locked` |
| Lint and format | Ruff (linter and formatter), including the `S` (bandit) rules |
| Type checker | mypy, strict mode, with the Pydantic plugin |
| Tests | pytest, with the anyio plugin for async tests |
| Migrations | Alembic, on SQLAlchemy 2.x; raw SQL via `op.execute` where needed (roles, grants, triggers) |

Layout: a uv workspace with three Python packages, each with its own `pyproject.toml` and `src/` directory:

```
pyproject.toml  workspace root (tool configuration, dev dependencies)
uv.lock
server/         package swairm_server: FastAPI API, WebSockets, MCP server, business logic
daemon/         package swairm_daemon: outbound connection, CLI adapters, isolation, local policy
shared/         package swairm_shared: server ↔ daemon protocol schemas and messages
web/            templates, JS and CSS for the UI
migrations/     Alembic migrations
tests/          one subdirectory per package
docs/
docker-compose.yml
```

- `swairm_daemon` may depend on `swairm_shared` only, never on `swairm_server`; `swairm_shared` depends on neither. This is enforced by Ruff banned imports (`flake8-tidy-imports`) and by a test, since uv does not enforce it. Both are added with the skeleton (#16).
- Package names are provisional: the project name is still an open question. They are renamed, if needed, before v0.1.0.
- The data access style (ORM or SQLAlchemy Core) is left to the data model issue.
- All tool versions are pinned (lockfile, pre-commit or CI action versions).

## Consequences

- One lockfile pins every dependency of every package; CI fails if it is stale.
- The daemon package stays small: fewer dependencies on operators' machines, smaller attack surface.
- Python 3.15 and ty are revisited at the start of the beta.
- Choosing Alembic brings SQLAlchemy into the server's dependencies.
