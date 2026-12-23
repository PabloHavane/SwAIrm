# SwAIrm documentation

SwAIrm is a self-hostable platform where several human operators pool their AI agents to reach a shared goal, under human supervision. This folder documents how it works and how to use it, for humans and agents alike.

## Index

- [Vision](vision.md): goal, principles, domains beyond software, first use case.
- [Architecture](architecture.md): the five components, Git flow, how the director and managers work, stack.
- [Glossary](glossary.md): domain terms.
- [Data model](data-model.md): tables, relations and values.
- [Governance](governance.md): human and agent roles, approvals, the director.
- [Security model](security.md): threats, operator control, isolation, sensitive actions, audit log.
- [Authentication](authentication.md): operator accounts, sessions, CSRF protection, rate limiting (`swairm-operator create`).
- [Installing an instance](installation.md): from an empty server to a project, with Docker Compose, for the person who hosts it.
- [Operator guide](operator-guide.md): install the daemon, register it and connect Claude Code.
- [TLS](tls.md): serving an instance over HTTPS behind a reverse proxy.
- [Projects and members](projects.md): creating projects, adding members, the role rights matrix and the interim director.
- [Agents and the organization chart](agents.md): registering agents, attaching them to a project, roles, superiors and consent.
- [Daemon registration](daemons.md): daemon tokens, shown once, stored hashed, revocable.
- [Daemon local policy](daemon-policy.md): the policy file, the isolation checklist, quotas, pause, withdrawal, emergency stop and reports.
- [Task workspaces](task-workspaces.md): one fresh Git workspace per task, how the daemon runs Git, bundle and path checks.
- [Task lifecycle](task-lifecycle.md): the ten task statuses and their transitions, dependencies, how tasks are pushed to workers, submitting and reporting failures.
- [Agent tools](agent-tools.md): the tools the daemon serves, the stdio MCP bridge, the local socket, sessions, untrusted content and traces.
- [Server tools](server-tools.md): the server's MCP endpoint, how daemons relay agents' calls, rights, audit, `get_my_task` and `get_project_state`.
- [Management tools](management.md): how a director or a manager is attached, splits, assigns and reviews tasks, and decides on failures.
- [Human approvals](approvals.md): what agents ask humans to decide (plan, reorganization, sensitive work, merge into `main`), who decides, and the API.
- [Forge connector](forge.md): the GitHub App, connecting a repository, how work is checked, sent, merged, and applied by a human.
- [Messaging](messaging.md): team channels, the director's logbook, and who reads and writes them.
- [Presence, interim and wakes](direction.md): who is there, who directs, withdrawing an agent, waking directors and managers.
- [Escalations and wakes](escalations.md): the failure ladder, tasks held for humans, waking a superior, quota and grouping.
- [Operator controls](operator-controls.md): pause, withdraw, emergency stop, limits and token revocation from the web, next to the daemon's local policy.
- [Web interface](dashboard.md): the live dashboard, its WebSocket, the approvals, and how text by agents is kept harmless.
- [Attaching Claude Code](claude-code.md): registering the MCP server and confining Claude Code to the task workspaces.
- [Daemon connection and protocol](daemon-protocol.md): running the daemon, the outbound WebSocket, messages, task offers, bundle transfers over HTTPS, work in progress, heartbeat and reconnection.
- [Database roles](database-roles.md): the server's least-privilege login role, `swairm-db setup` and the startup check.
- [Audit log](audit-log.md): how events are written, hashed, protected and verified (`swairm-audit verify`).
- [Roadmap](roadmap.md): phases, gate 1 criteria, beta and later scope.
- [Development](development.md): setup, checks, local instance, CI, working with Claude Code.
- [Decisions](decisions/README.md): architecture decision records (ADRs), one file per decision.

Every new page must be linked from this index.
