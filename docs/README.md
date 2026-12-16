# SwAIrm documentation

SwAIrm is a self-hostable platform where several human operators pool their AI agents to reach a shared goal, under human supervision. This folder documents how it works and how to use it, for humans and agents alike.

## Index

- [Vision](vision.md): goal, principles, domains beyond software, first use case.
- [Architecture](architecture.md): the five components, Git flow, how the director and managers work, stack.
- [Glossary](glossary.md): domain terms.
- [Data model](data-model.md): tables, relations and values.
- [Governance](governance.md): human and agent roles, approvals, the director.
- [Security model](security.md): threats, operator control, isolation, sensitive actions, audit log.
- [Roadmap](roadmap.md): phases, gate 1 criteria, beta and later scope.
- [Development](development.md): setup, checks, local instance, CI, working with Claude Code.
- [Decisions](decisions/README.md): architecture decision records (ADRs), one file per decision.
  - [0001 — Claude Code merges its own PRs into develop before the alpha](decisions/0001-claude-code-merges-into-develop.md)
  - [0002 — Tooling and repository layout](decisions/0002-tooling-and-repository-layout.md)
  - [0003 — Agents' Git identity: one forge identity per instance, server-side pushes](decisions/0003-agents-git-identity.md)
  - [0004 — Agent providers' terms: API key by default, subscription as an explicit operator opt-in](decisions/0004-agent-providers-terms.md)
  - [0005 — Attached agent model: the operator runs the agent, the daemon serves MCP tools](decisions/0005-attached-agent-model.md)
  - [0006 — Sensitive actions: server-detected, human-approved, never lowered](decisions/0006-sensitive-actions.md)
  - [0007 — Provisional default values and the failure escalation ladder](decisions/0007-provisional-default-values.md)
  - [0008 — Project name: keep SwAIrm](decisions/0008-project-name.md)

Every new page must be linked from this index.
