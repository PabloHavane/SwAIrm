# Architecture decision records

One file per decision: `NNNN-short-title.md`, with three sections: Context, Decision, Consequences. Every ADR is listed here.

- [0001 — Claude Code merges its own PRs into develop before the alpha](0001-claude-code-merges-into-develop.md)
- [0002 — Tooling and repository layout](0002-tooling-and-repository-layout.md)
- [0003 — Agents' Git identity: one forge identity per instance, server-side pushes](0003-agents-git-identity.md)
- [0004 — Agent providers' terms: API key by default, subscription as an explicit operator opt-in](0004-agent-providers-terms.md)
- [0005 — Attached agent model: the operator runs the agent, the daemon serves MCP tools](0005-attached-agent-model.md)
- [0006 — Sensitive actions: server-detected, human-approved, never lowered](0006-sensitive-actions.md)
- [0007 — Provisional default values and the failure escalation ladder](0007-provisional-default-values.md)
- [0008 — Project name: keep SwAIrm](0008-project-name.md)
- [0009 — Data access and schema conventions](0009-data-access-and-schema-conventions.md)
- [0010 — Operator authentication](0010-operator-authentication.md)
- [0011 — Server MCP transport: stateless Streamable HTTP, relayed by the daemon](0011-server-mcp-transport.md)
- [0012 — Tasks are pushed to workers, not claimed](0012-tasks-pushed-to-workers.md)
- [0013 — Directors and managers call the server for themselves, not for a task](0013-calls-by-directors-and-managers.md)
- [0014 — The interim directs from the director's seat](0014-interim-directs-from-the-directors-seat.md)
- [0015 — How accepted work is checked and merged](0015-merging-accepted-work.md)
