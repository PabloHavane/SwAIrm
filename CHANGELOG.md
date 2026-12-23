# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- The operator's side in containers: `agent.sh` sets up and runs the daemon, Claude Code and a network filter, each in its own container. The agent sees neither the daemon's token nor its policy, nor the operator's files and network. `swairm-daemon setup` asks for the settings and writes them.
- One-script installation: `install.sh` generates the secrets, starts the whole instance in containers and creates the first account. Caddy is part of the instance and brings HTTPS; the server's port is no longer published. **An existing `.env` needs `SWAIRM_DOMAIN`, and `SWAIRM_BIND=0.0.0.0` to be reached from other machines**, and `FORWARDED_ALLOW_IPS` is no longer read.
- Guides to [install an instance](docs/hosting/installation.md) and to [connect an agent](docs/operators/operator-guide.md); **My agents** registers daemons and agents, and attaches them to a project.
- Operator controls, on the web and in the API: pause, withdraw or stop one's own agents on the server, limit their tasks, revoke a daemon's token; an alert while no interim director is named.
- Web interface: the approvals page, with what the server knows about each request apart from what agents wrote, the diff, and the decision.
- Web interface: sign in, projects, and a live dashboard of a project's tasks, agents, organization chart and logbook, under a strict Content Security Policy.
- GitHub connector: the server checks each deliverable, matches the sensitive-action rules (S1 to S9), sends it to its own branch and pull request, and merges it into `develop` once accepted and once the checks pass (ADR 0015). Reviewers read the diff with `read_deliverable`; owners and maintainers add sensitive paths; administrators connect a repository with `swairm-forge`. Tasks have a new status, `merging`. The server image now contains Git.
- Presence, interim and wakes: directors and managers wait for events with `wait_for_events`; the designated interim directs while the director is away, and the project goes on standby when nobody can; a withdrawn or stopped agent's task goes back to its team without counting as a failure. Owners can change the project's goal.
- Escalations: the server hands a task that fails too often to its manager's superior, then holds it for the humans, who retry or cancel it (ADR 0007). Agents ask to wake their direct superior with `report_progress` and `escalate`, within the project's hourly quota; close requests are grouped into one wake.
- Messaging: one team channel per manager (`send_message`, `read_messages`) and the director's logbook (`write_logbook`), readable by every agent of the project and by its members, delivered as untrusted data.
- Human approvals: directors propose the plan (`propose_plan`), directors and managers propose reorganizations (`propose_reorganization`) and hold risky work, and directors ask for merges into `main` (`request_approval`). Owners and maintainers decide through the API. The server executes exactly what was shown, only after approval, and audits every decision.
- Management tools: a director or a manager reads its team and tasks, splits tasks into subtasks, publishes them to its team, to one worker or to a manager, reviews deliverables, and retries, splits or hands over failed tasks. It is attached with `swairm-daemon mcp --agent`, and only if the operator's policy lists it in `management_agents` (ADR 0013). Accepted work waits for a human until the server can analyse deliverables.
- Agents and organization chart: operators register agents on their daemons and attach them to a project; owners and maintainers place them (role, superior, domain) within the project's team size and depth; the lead owner designates the director; an agent becomes a manager only with its operator's personal consent.
- Project instructions for Claude Code (`CLAUDE.md`), reviewer and product owner sub-agents.
- Documentation index (`docs/README.md`) and ADR folder, with ADR 0001.
- README describing the project, its principles and its status.
- Issue forms (task, bug, decision), pull request template and security policy (`SECURITY.md`).
- ADR 0002: tooling (Python 3.14, uv workspace, Ruff, mypy, pytest, Alembic) and repository layout.
- ADR 0003: agents act on the forge through one server-held identity per instance; daemons send Git bundles.
- ADR 0004: agent CLIs run with an API key by default; subscription use is an explicit operator opt-in.
- ADR 0005: attached agent model: operators run their own MCP-capable agent; the daemon serves MCP tools and guards task workspaces.
- ADR 0006: list of sensitive actions, detected by the server and approved by a human before merging into `develop`.
- ADR 0007: provisional default values and a failure escalation ladder (next agent up, then a human).
- ADR 0008: keep the name SwAIrm; spelling `SwAIrm` in prose, `swairm` in code.
- Public docs: vision, architecture and glossary.
- Public docs: data model, governance and security model.
- Public roadmap with gate 1 criteria; `docs/` is now the in-repo reference instead of the private scoping document.
- Repository skeleton: uv workspace (server, daemon, shared), Docker Compose with PostgreSQL and health checks, CI (lint, types, tests, Compose), Dependabot security updates.
- Alpha data model: tables, values and integrity rules, with the initial Alembic migration and ADR 0009 (SQLAlchemy ORM, psycopg 3, UUIDv7 keys, text enums with CHECK).
- Task transport: the server offers tasks to daemons on their connection, and exchanges Git bundles with them over two HTTPS routes, authenticated by the daemon token and scoped to the daemon's own tasks in progress. Uploads are capped, rate-limited, kept as each task's latest bundle and audited. The daemon accepts offers under its local policy, downloads the base bundle and creates the workspace, and sends the work in progress on a timer and on withdrawal. A refused workspace ends its task. The Docker image keeps bundles in a volume.
- Agent tools: `swairm-daemon mcp` is an stdio MCP server, built with the official MCP Python SDK, that serves `wait_for_task` and `submit_work` to the operator's agent. It relays each call to the daemon over a private Unix socket. The daemon serves only its own user, applies the local policy to every call, binds each task to one agent session, marks task text from other agents as untrusted, and traces every call. Task offers carry the task title and description. Guide for attaching Claude Code.
- Server tools: the server serves MCP tools with the official MCP Python SDK at `POST /api/daemon/mcp` (stateless Streamable HTTP, ADR 0011). Daemons relay their agent's calls for the task bound to its session. Every call is checked against the agent's role and its operator's rights, deny by default, and audited. First tools: `get_my_task` and `get_project_state`, also served by the daemon to the agent.
- Task lifecycle: a state machine over the nine task statuses, where any other move is refused and every move is audited. Published tasks become `ready` once their dependencies are `done`. At each heartbeat the server assigns ready tasks to idle workers of the task's team and offers them (ADR 0012). The daemon's acceptance starts the work; a refusal or silence puts the task back. Submitting the final work moves the task to `in_review`. New worker tool `report_failure` counts failures up to `failed` at `max_attempts`. Observers' agents never take tasks (`task.work` right).
- Task lifecycle, follow-ups: a submission sent again after a lost answer succeeds when the server already holds the same work; the server takes back a task held `in_progress` for 25 hours, as a failed attempt; finishing a task readies the tasks waiting for it at once; a daemon gets at most one round of offers per heartbeat interval; the reason given to `report_failure` stays in the audit log even if the tool fails.
- Task workspaces: the daemon creates one fresh Git workspace per task under a workspace root outside the operator's home, with no remote and no hooks. It brings the agent's work into a private copy and runs its Git commands there, with no inherited configuration. It refuses a Git directory that holds links or was tampered with, and builds size-capped bundles of the task branch only, descending from the base, and refuses paths outside the workspace, including links. The emergency stop leaves the workspace on disk for inspection.
- Daemon local policy: a private TOML policy file (allowed tools, workspace root, quotas with the ADR 0007 defaults, isolation checklist acknowledgement), enforced by a local gate that fails closed. The `swairm-daemon pause`, `resume`, `withdraw` and `stop` commands, plus Ctrl+C for the emergency stop and Ctrl+\\ for withdrawal. Overdue tasks are marked. Every refusal and command is reported to the server and audited.
- Daemon connection: the `swairm-daemon` command connects out to the server over `wss://` only, with its token read from a private file. The connection has a heartbeat and reconnects with backoff. The server validates every message against versioned schemas shared with the daemon, refuses browsers, rate-limits connection attempts, keeps one live connection per daemon and checks the token again at each heartbeat.
- Projects and members: project creation with a lead owner, members added by owners and maintainers (maintainers cannot add owners), role changes and removals by owners, interim director designated by the lead owner; a rights matrix enforced on every project route, deny by default; audit events for every change.
- Daemon registration: tokens shown once and stored as SHA-256 hashes, final and audited revocation that closes the daemon's live connections, `last_seen_at` tracking.
- Operator accounts and authentication: Argon2id password hashes, server-side sessions in a `__Host-` cookie, CSRF token and Fetch Metadata checks, rate limiting per client and per account, generic errors, audit events; registration closed by default (`SWAIRM_REGISTRATION`), accounts created with `swairm-operator create`. TLS deployment guide.
- Server database connection under `swairm_server`, a least-privilege role set by `swairm-db setup` (the `migrate` Compose service) and checked by the server at startup; new required `SWAIRM_SERVER_DB_PASSWORD` setting.
- Audit log: append-only `audit_event` (triggers refuse updates, deletes and truncation; `swairm_app` role limited to read and insert), SHA-256 hash chain over a documented canonical serialization, a single writer (`record_event`) and a verification command (`swairm-audit verify`).
- Disposable test stack (`compose.test.yml`) that runs the database tests against a throwaway PostgreSQL, locally and in CI.

### Security

- Daemon: an emergency stop cuts the uploads in flight, task events have their own report queue, an idle agent session gives its place, task titles cannot hold characters that disguise them. Server: uploads are capped for the whole instance, and refused when the disk runs short.
- Slow and numerous connections are bounded: uvicorn's limits in the server image, and timeouts and a cap in the documented Caddy configuration. The server gives a request body 20 seconds and 1 MiB, bundle uploads aside. A client address has at most 40 requests in progress.
- Development guide: how to use Claude Code cloud sessions, which settings apply in each kind of session, and what protects `main` there.
- Security reviewer agent: findings on contributor tooling block only on a realistic exploitation path within the guards' documented scope; unverified assumptions never block; one re-review after fixes.
- Session guard: `gh api` is allowed read-only on this repository's endpoints (any method, field, input, header, host or GraphQL option is refused), `gh` filters mentioning `env` are refused, and a `gh` word given as text to a read-only program (`grep -rn gh docs`) is no longer refused.
- Claude Code sandbox settings are committed in `.claude/settings.json` for every contributor, with GitHub CLI and SSH credentials hidden from commands and file tools.
- Session guard: pull requests can only be created for, moved to or merged into `develop`, `gh pr merge --admin` is refused, and `git push` is refused from `main` or `develop`, so auto mode needs no prompt to keep `main` human-only.
- Reviewer, security reviewer and product owner sub-agents get a read-only hook: they can no longer merge, edit or comment through `gh`.
- Session guard: clustered short flags (`-cw`, `-fe`, `-dR`) and `--editor=true` can no longer open a browser or an editor, or name another repository. The read-only hook refuses multi-line commands and `#` outside quotes, and now accepts `$` inside single quotes. A command without `gh` or `git` that the session guard cannot parse (an apostrophe in a heredoc) is no longer refused.

### Changed

- Quality gate: a `security-reviewer` sub-agent reviews security-labelled or sensitive PRs; a `developer` sub-agent may implement well-scoped issues under supervision; Claude Code's Bash sandbox (documented in `docs/development.md`) and a hook keep it from pushing, calling GitHub or touching credentials; a session guard keeps unsandboxed `gh` commands from reading files outside the repository.
- ADR 0006: rule S8 also covers files that CI workflows execute or load.
- Reviewer sub-agent: explicit token budget (diff first, targeted reads, review sized to risk, at most 5 findings, 8 turns).
- Security by design made explicit in `CLAUDE.md`, the task form and the reviewer's checks.
- Product owner sub-agent: same token budget (6 turns). Every future sub-agent must carry one (`CLAUDE.md`).
- Quality gate: the `reviewer` sub-agent now also checks acceptance criteria, scope and open questions, replacing the `product-owner` sub-agent (one cold start less per PR); gate agents get the list of changed files, and a small fix commit gets a re-review of its new commits only.
- Docs consistency pass: the README describes the attached agent model (the daemon never launches an agent); work in progress wording aligned on committed work (ADR 0005); pull request template asks for the security reviewer and the sensitive paths; Claude Code guards described accurately in `docs/development.md`; `CLAUDE.md` forbids publishing a weakness that still works.
