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
migrations/       Alembic migrations (configuration: alembic.ini)
tests/            one subdirectory per package; tests/server/db needs PostgreSQL
proxy/            the instance's HTTPS proxy (Caddy)
operator/         the operator's containers: daemon, agent, network filter
agent.sh          sets up and runs them
install.sh        sets up and updates an instance
compose.yml       the instance: proxy, server, PostgreSQL
compose.test.yml  disposable test stack (database tests)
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

`uv run pytest` skips the database tests (marked `db`) when no test database is configured. Run them with the test stack below.

### Database tests

```sh
docker compose -f compose.test.yml run --rm --build test
docker compose -f compose.test.yml down --volumes
```

- `compose.test.yml` starts a throwaway PostgreSQL (data in memory, no published port, internal network without Internet access) and runs `pytest -m db tests/server/db` in a container that sees only the source directories, read-only: no `.env`, `.git` or `.claude`.
- The tests migrate the database up and down, check that the migrations build exactly the models, and check the integrity rules of the [data model](concepts/data-model.md).
- They refuse a database whose name does not end in `_test`, because they drop every table. Never point `SWAIRM_TEST_DATABASE_URL` at a real instance.
- With `SWAIRM_REQUIRE_DB` set (as in the test stack and CI), a missing database fails the run instead of skipping it.
- **Claude Code**: the Docker socket gives root-equivalent access to the machine, so Docker stays out of the sandbox except for these two exact commands, which you add to `sandbox.excludedCommands` in `.claude/settings.local.json` (no ` *` suffix: extra arguments such as `-v` stay refused). Run them bare: a pipe or another argument makes them sandboxed again. `compose.test.yml` itself is reviewed like other build files (rule S9): it must keep its read-only source mounts, no privileged mode and no host network.

### Migrations

```sh
SWAIRM_DATABASE_URL=postgresql+psycopg://user:password@host:5432/swairm uv run alembic upgrade head
```

On an instance, `swairm-db setup` applies them and also sets the server's login role ([Database roles](hosting/database-roles.md)).

Migrations live in `migrations/versions/`, one file per revision named `NNNN_slug.py`, and are hand-reviewed. A new table or column goes in a new revision with its `downgrade()`, mirrored in `server/src/swairm_server/db/models.py`; the database tests fail if the two differ. Conventions: [ADR 0009](decisions/0009-data-access-and-schema-conventions.md).

To add a dependency: `uv add --package swairm-server <name>` (or `--dev` for a tool), then commit `uv.lock`.

## Local instance

```sh
./install.sh --domain localhost    # again after a change: it rebuilds
curl --insecure https://localhost/health
docker compose down       # add --volumes to delete the database and the bundles
```

- The script writes `.env`, with a domain name and two passwords without which Compose refuses to start. Never commit it.
- The one-shot `migrate` service applies the migrations as the owner and sets the server's `swairm_server` role, then exits; the server starts after it and never gets the owner's password ([Database roles](hosting/database-roles.md)).
- All containers run as non-root users, with all capabilities dropped and `no-new-privileges`; the filesystems of the proxy, the server and the migrate service are read-only.
- PostgreSQL is reachable only on the internal Compose network. Only the proxy publishes ports.
- **TLS**: on `localhost`, the proxy signs the certificate itself ([TLS](hosting/tls.md)).
- Registration is closed by default: create accounts with `swairm-operator create` ([Authentication](internals/authentication.md)).

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and push to `develop` and `main`:

| Job | What it checks |
|---|---|
| `lint` | `uv sync --locked`, Ruff lint and format, mypy |
| `test` | pytest, then the database tests in `compose.test.yml` |
| `compose` | `install.sh` starts the whole stack, which answers over HTTPS only, and keeps its configuration when run again; the [operator's containers](operators/containers.md#checks) are isolated |

The three jobs are required status checks on `develop` and `main`. The workflow token is read-only, checkouts keep no credentials, and actions and images are pinned by commit SHA or digest.

## Dependencies

Dependabot raises alerts and security-update pull requests only, for uv, GitHub Actions and the Docker images of the server, the proxy and the operator's containers (`.github/dependabot.yml`). Version updates are done by hand. The PostgreSQL image in `compose.yml` is also updated by hand.

## Working with Claude Code

Contributors who use Claude Code should run it in its Bash sandbox. The sandbox confines every shell command, including those of sub-agents such as `developer`, so that a prompt-injected agent cannot read your GitHub or SSH credentials, write outside the repository, or reach GitHub. It is the main control for every sandboxed command. The commands excluded from the sandbox (below) run with your credentials, and the session guard is their only control; the `developer` agent's hook (`.claude/hooks/developer_guard.py`) adds a second line for that agent. Both guards are best effort.

The sandbox is turned on for everyone by the committed [`.claude/settings.json`](../.claude/settings.json), and `tests/test_claude_settings.py` checks that it stays on. You need:

- Claude Code 2.1.341 or later (credentials hidden by default; the write block below needs 2.1.314);
- on Linux and WSL2, `bubblewrap` and `socat`; macOS uses its built-in sandbox. With `failIfUnavailable`, Claude Code refuses to run commands when the sandbox cannot start, instead of running them unconfined;
- `git config --local push.autoSetupRemote true`, run once, so that a plain `git push` publishes a new branch.

The committed settings hold:

- the sandbox: on, with no unsandboxed fallback (`allowUnsandboxedCommands: false`), write access to the uv cache (`~/.cache/uv`), a network allowlist limited to the Python package index, and GitHub denied;
- the excluded commands described below;
- hidden credentials: `~/.config/gh` (not hidden by Claude Code by default) and the `GH_TOKEN` and `GITHUB_TOKEN` variables, on top of the SSH, cloud and Claude Code credentials Claude Code hides by default;
- for the Read, Grep, Glob, Write and Edit tools, which the Bash sandbox does not confine: `blockWritesOutsideWorkingDirectories`, and `Read(~/.config/gh/**)` and `Read(~/.ssh/**)` deny rules (Claude Code applies them to Grep and Glob on a best-effort basis);
- the session guard hook.

The committed settings are a secure default, not a lock: your local or user settings take precedence and can change them, and only managed settings could enforce them. Keep personal additions in `.claude/settings.local.json` (not committed): array settings such as `excludedCommands` and `permissions.deny` add up across files. These settings can only be set in your user settings (`~/.claude/settings.json`) and are recommended:

- `"sandbox": { "network": { "strictAllowlist": true } }`: hosts outside the allowlist are refused instead of being left to auto mode's classifier. A command that needs a new host fails until the host is added to the committed allowlist.
- `"permissions": { "disableBypassPermissionsMode": "disable" }`: the mode that skips every permission check cannot be turned on by mistake.

`blockReadsOutsideWorkingDirectories` is not committed. It also hides the home directory from sandboxed commands, so tools installed there (uv in `~/.local/bin`, its cache in `~/.cache/uv`) disappear, and while it is on, Claude Code ignores the `allowRead` and `allowWrite` entries of repository settings: no committed setting can repair it. To use it, set it in your user settings together with `sandbox.filesystem.allowRead` and `allowWrite` entries for your own toolchain paths, and check that `uv sync` and `uv run pytest` still work.

References: [settings reference](https://code.claude.com/docs/en/settings-reference) (scopes and minimum versions of each key), [sandbox reference](https://code.claude.com/docs/en/sandbox-reference) (credentials hidden by default), [permission rules](https://code.claude.com/docs/en/permissions).

What it does and does not do:

- Sandboxed commands cannot read `~/.config/gh` or SSH private keys, cannot write outside the repository (nor to `.git/hooks`, `.git/config` or `.claude/` settings), and cannot reach GitHub.
- The excluded commands run outside the sandbox, with your credentials, only when the Bash call is that command alone. `git push`, `git fetch` and `git pull` are excluded with no arguments, because Git options such as `--upload-pack`, `--receive-pack` and `--exec` run an arbitrary command. For the same reason `git push -u origin <branch>` stays refused: `push.autoSetupRemote` (see above) gives the same result with a bare `git push`. (A pinned form such as `git -C <clone> push` is not recognised as excluded and stays sandboxed.) Run them, and `gh`, from the repository root only (the session guard below enforces it). `gh` is excluded subcommand by subcommand, and any other `gh` command stays sandboxed, without your token: never `gh alias` or `gh extension`, which can run shell commands. `gh api` is excluded for reads of this repository only (milestones, rulesets, CI state), written `gh api repos/<owner>/<repo>/<path> [options]`: the endpoint comes right after `api`, without a leading `/` or `{owner}` placeholders, and must belong to the repository named by `origin`, since your token also reaches your other repositories and account data. The session guard refuses any method, field, input, header, host or GraphQL option, any of which could turn the call into a write. For any `gh` command, it also refuses `--jq`, `-q` or `--template` filters (`-t` for `gh api`), grouped with other short flags or not, that mention `env`, which could print environment variables the sandbox hides.
- These exclusions hold for the main session and every sub-agent. The `developer` agent's hook blocks `git push`, every `gh` command and the Git options above for that agent; other sessions and sub-agents go through the session guard only. Excluded commands run with your credentials and can read any file you can read. The project's session guard (`.claude/hooks/session_guard.py`, wired in the committed `.claude/settings.json` for every session and sub-agent) therefore only lets through a `gh` command that is a single simple command with no shell syntax, whose file options name regular files, and that names no file outside the repository or Claude Code's temporary folder. Write a long PR or issue body to a file in the temporary folder and pass it with `--body-file`. Create that file with the Write tool, not a shell heredoc. A Bash call that mentions `gh`, or `git` with `push`, `fetch` or `pull`, is checked, and refused if it has shell syntax. The only exception is text given to a program that just reads or prints it (`grep`, `rg`, `cat`, `ls`, `echo`… with no command substitution), as in `grep -rn gh docs`, and `gh` in a local `git` command such as `git log --grep gh`. This is a bounded heuristic: anything it does not recognise is checked. A call the guard cannot parse (an unbalanced quote, an apostrophe in a heredoc) is refused if it mentions `gh` at all.
- The Read, Grep, Glob, Write and Edit tools are not sandboxed: the write block keeps Write and Edit inside the working directories, the deny rules keep the file tools out of GitHub CLI and SSH credentials, and the hook keeps the `developer` agent out of `.git/`, `.claude/`, `.github/` and `CLAUDE.md`.
- Claude Code's documentation states that the sandbox is not a security boundary on its own: it reduces risk, it does not remove it.
- While a command runs, the sandbox puts empty placeholder files (`.bashrc`, `.mcp.json`, `.claude/settings.json`…) in the repository. Never commit them: stage files by name, not with `git add -A`.

Before pushing a branch the `developer` agent worked on, check that:

- `git status` shows only the expected files;
- `.git/hooks` holds no new file other than the `*.sample` ones, and `git config --local -l` is unchanged;
- no nested `.git` nor `.git/modules` exists, and `.gitmodules` is unchanged;
- the diff does not touch `.claude/`, `.github/` or `CLAUDE.md` unless the brief asked for it.

### Branches and squash merges

Pull requests into `develop` are squash-merged: each one lands as a single new commit, and the branch's own commits never reach `develop`. Hence:

- start every branch from an up-to-date `develop`, never from another open branch: once the first one is squash-merged, the second one carries its old commits and conflicts with their squashed copy;
- when two open pull requests touch the same lines (often the top of `CHANGELOG.md`), the second one conflicts after the first is merged: merge `develop` into it and keep both changes;
- a branch is done once merged: create a new one from `develop` for follow-up work.

### Cloud sessions

Claude Code can also run in an Anthropic-hosted cloud session (claude.ai/code, or the Code tab of the mobile app), on a fresh clone of the repository in an isolated VM. What applies there depends on how the session is started ([settings in cloud sessions](https://code.claude.com/docs/en/settings)):

| Session | `.claude/settings.json` (hooks, permission rules, `env`) |
|---|---|
| One repository, outside a project | read: the session guard runs |
| A thread in a project | not applied, however many repositories the project has |
| Several repositories, outside a project | only plugin keys are read |

`.claude/settings.local.json`, `CLAUDE.local.md` and your user settings are never in the cloud. The documentation does not say whether the `sandbox` keys take effect in the VM: the VM is the isolation there.

How to work there:

- Start a session on this repository alone, outside a project, so that the session guard runs.
- Connect GitHub through the Claude GitHub App restricted to this repository, rather than by sending your local `gh` token. GitHub credentials stay on Anthropic's side and a proxy attaches them; the proxy does not limit which branches a push updates.
- The proxy blocks GitHub's GraphQL API, so `gh pr` and `gh issue` fail; `gh api` works but the session guard allows only reads of this repository. Push the branch, then create the pull request from the session in claude.ai/code or the app.
- The default network level ("Limited") includes the Python package index; no secret is needed.

Where the guard does not run (project threads), and for anything the proxy lets through, `main` and `develop` rely on GitHub's rulesets only. A separate GitHub identity for Claude (#55) is what makes merging into `main` impossible for an agent; until then, prefer single-repository sessions, where the guard runs, and use project threads, where it does not, only for tasks that need no GitHub write access.

Reference: [Claude Code on the web](https://code.claude.com/docs/en/claude-code-on-the-web), [cloud environments](https://code.claude.com/docs/en/cloud-environments).

### Keeping `main` human-only, without prompts

The owner may run Claude Code in auto mode, with no permission prompt to approve. The session guard therefore keeps every session and sub-agent away from `main` on its own:

- `gh pr create` must name its base explicitly (`--base develop`: without it, gh may read the base from Git config), and `gh pr create` and `gh pr edit` accept no base other than `develop` (`--base`, `-B`, in every spelling);
- `gh pr merge` must name the pull request by number right after `merge` (`gh pr merge 54 --squash`), never uses `--admin`, and the guard asks GitHub for its base (`gh pr view <n> --json baseRefName`): anything but `develop`, or no answer, is refused;
- a bare `git push` is refused while `main`, `develop` or a detached HEAD is checked out.

The `reviewer` and `security-reviewer` agents also carry a read-only hook (`.claude/hooks/reviewer_guard.py`): their Bash calls may only chain read programs (`gh pr view/diff/checks/list`, `gh issue view/list`, `gh run view/list`, `git diff/log/show/status…`, `grep`, `cat`, `head`…; not `sort` nor `uniq`, which can write files) with `;`, `&&`, `||` or `|`, on one line, with no redirect, `#` or backslash outside quotes and no expansion outside single quotes (`grep 'token$'` is fine, `grep "$HOME"` is not).

Scope: the guards are aimed at Claude's own mistakes and at crude prompt injection, and must not get in the way of normal work. Determined attacks against them are out of scope while the project has low exposure and no unknown contributors. The `security-reviewer` agent blocks a tooling change only on a realistic exploitation path within this scope, and keeps its full depth for product code (`.claude/agents/security-reviewer.md`). Revisit with issue #57 and a separate GitHub identity for Claude once unknown contributors appear.

Limits: both guards read the command text, so they are best effort and do not replace the sandbox or GitHub's own rules. A separate GitHub identity for Claude, with reduced rights, is planned.

Reference: [Claude Code sandboxing](https://code.claude.com/docs/en/sandboxing.md) and the [settings reference](https://code.claude.com/docs/en/settings-reference.md).
