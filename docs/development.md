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

## Working with Claude Code

Contributors who use Claude Code should run it in its Bash sandbox. The sandbox confines every shell command, including those of sub-agents such as `developer`, so that a prompt-injected agent cannot read your GitHub or SSH credentials, write outside the repository, or reach GitHub. It is the main control; the session guard and the `developer` agent's hook (`.claude/hooks/developer_guard.py`) are best-effort second lines.

Put this in `.claude/settings.local.json` (personal, not committed; Linux needs `bubblewrap` and `socat`), and run `git config --local push.autoSetupRemote true` once, so that a plain push publishes a new branch:

```json
{
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false,
    "excludedCommands": [
      "git push", "git fetch", "git pull",
      "gh pr view *", "gh pr diff *", "gh pr checks *", "gh pr list *",
      "gh issue view *", "gh issue list *", "gh run view *", "gh run list *", "gh run watch *",
      "gh pr create *", "gh pr edit *", "gh pr merge *", "gh pr comment *",
      "gh issue create *", "gh issue edit *", "gh issue comment *"
    ],
    "filesystem": { "allowWrite": ["~/.cache/uv"] },
    "credentials": { "files": [{ "path": "~/.config/gh", "mode": "deny" }] },
    "network": {
      "allowedDomains": ["pypi.org", "files.pythonhosted.org"],
      "deniedDomains": ["github.com", "*.github.com", "*.githubusercontent.com"]
    }
  },
  "permissions": { "blockWritesOutsideWorkingDirectories": true }
}
```

What it does and does not do:

- Sandboxed commands cannot read `~/.config/gh` or SSH private keys, cannot write outside the repository (nor to `.git/hooks`, `.git/config` or `.claude/` settings), and cannot reach GitHub.
- The excluded commands run outside the sandbox, with your credentials, only when the Bash call is that command alone. `git push`, `git fetch` and `git pull` are excluded with no arguments, because Git options such as `--upload-pack`, `--receive-pack` and `--exec` run an arbitrary command. (A pinned form such as `git -C <clone> push` is not recognised as excluded and stays sandboxed.) Run them, and `gh`, from the repository root only (the session guard below enforces it). `gh` is excluded subcommand by subcommand, and any other `gh` command stays sandboxed, without your token: never `gh alias` or `gh extension`, which can run shell commands, nor `gh api`, which would hand any API call, repository administration included, to your token.
- These exclusions hold for the main session and every sub-agent. Only the `developer` agent has a hook that blocks `git push`, `gh` and the Git options above. Excluded commands run with your credentials and can read any file you can read. The project's session guard (`.claude/hooks/session_guard.py`, wired in the committed `.claude/settings.json` for every session and sub-agent) therefore only lets through a `gh` command that is a single simple command with no shell syntax, whose file options name regular files, and that names no file outside the repository or Claude Code's temporary folder. Write a long PR or issue body to a file in the temporary folder and pass it with `--body-file`. Create that file with the Write tool, not a shell heredoc: a Bash call that mentions `gh` is checked as a `gh` command, and one with shell syntax or an unbalanced quote is refused.
- The Write and Edit tools are not sandboxed: `blockWritesOutsideWorkingDirectories` keeps them inside the repository, and the hook keeps the `developer` agent out of `.git/`, `.claude/`, `.github/` and `CLAUDE.md`.
- Claude Code's documentation states that the sandbox is not a security boundary on its own: it reduces risk, it does not remove it.
- While a command runs, the sandbox puts empty placeholder files (`.bashrc`, `.mcp.json`, `.claude/settings.json`…) in the repository. Never commit them: stage files by name, not with `git add -A`.

Before pushing a branch the `developer` agent worked on, check that:

- `git status` shows only the expected files;
- `.git/hooks` holds no new file other than the `*.sample` ones, and `git config --local -l` is unchanged;
- no nested `.git` nor `.git/modules` exists, and `.gitmodules` is unchanged;
- the diff does not touch `.claude/`, `.github/` or `CLAUDE.md` unless the brief asked for it.

### Keeping `main` human-only, without prompts

The owner may run Claude Code in auto mode, with no permission prompt to approve. The session guard therefore keeps every session and sub-agent away from `main` on its own:

- `gh pr create` must name its base explicitly (`--base develop`: without it, gh may read the base from Git config), and `gh pr create` and `gh pr edit` accept no base other than `develop` (`--base`, `-B`, in every spelling);
- `gh pr merge` must name the pull request by number right after `merge` (`gh pr merge 54 --squash`), never uses `--admin`, and the guard asks GitHub for its base (`gh pr view <n> --json baseRefName`): anything but `develop`, or no answer, is refused;
- a bare `git push` is refused while `main`, `develop` or a detached HEAD is checked out.

The `reviewer`, `security-reviewer` and `product-owner` agents also carry a read-only hook (`.claude/hooks/reviewer_guard.py`): their Bash calls may only chain read programs (`gh pr view/diff/checks/list`, `gh issue view/list`, `gh run view/list`, `git diff/log/show/status…`, `grep`, `cat`, `head`…; not `sort` nor `uniq`, which can write files) with `;`, `&&`, `||` or `|`, on one line, with no redirect, `#` or backslash outside quotes and no expansion outside single quotes (`grep 'token$'` is fine, `grep "$HOME"` is not).

Scope: the guards are aimed at Claude's own mistakes and at crude prompt injection, and must not get in the way of normal work. Determined attacks that craft shell syntax to fool them (comments, heredocs or quoting that hide a line) are out of scope while the project has low exposure and no unknown contributors; the sandbox still runs such hidden lines without your credentials. Revisit with issue #57 and a separate GitHub identity for Claude once unknown contributors appear.

Limits: both guards read the command text and can be fooled by forms they do not foresee; the push check looks at the branch name only, not at its upstream (a feature branch set to track `main` would still push there; the `main` ruleset still requires a pull request); a hook that fails to launch at all lets the call through. The real fix is a separate GitHub identity for Claude, with Write access only, while the `main` ruleset requires a review from the owner, the only bypass actor.

Reference: [Claude Code sandboxing](https://code.claude.com/docs/en/sandboxing.md) and the [settings reference](https://code.claude.com/docs/en/settings-reference.md).
