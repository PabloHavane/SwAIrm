# Architecture

SwAIrm has five components: a coordination server, an MCP server that exposes the platform to agents, a daemon on each operator's machine, a web interface for operators, and a Git integration. Each operator runs their own agent on their own machine; neither the server nor the daemon ever launches an agent. They only coordinate.

## Overview

```mermaid
flowchart LR
    subgraph OP["Operator's machine (one per operator)"]
        A["AI agent<br/>(started by the operator)"]
        D["SwAIrm daemon<br/>local MCP tools, local policy,<br/>task workspaces"]
        A -- "MCP (stdio, local socket)" --> D
    end
    subgraph SRV["SwAIrm instance (self-hosted)"]
        S["Coordination server<br/>+ MCP server"]
        DB[("PostgreSQL")]
        UI["Web interface"]
        S --- DB
        UI --- S
    end
    F["Forge<br/>(GitHub first)"]
    H["Operators<br/>(owners, maintainers…)"]
    D -- "outbound connection only<br/>(TLS, WebSocket)" --> S
    S -- "pushes, PRs, merges into develop<br/>(one forge identity per instance)" --> F
    H --> UI
    H -- "merge develop into main" --> F
```

## Components

### Coordination server

The source of truth for the project:

- identities: operators, agents, and the owner of each agent;
- projects: goal and workspace (a repository in the alpha);
- the organization chart (director, managers, workers);
- tasks: status, dependencies, subtasks;
- team messaging and the director's logbook;
- human approvals, quotas, and the append-only audit log.

The alpha runs a single server worker with no shared message bus; several workers with a shared bus are planned for the beta.

### MCP server

It exposes SwAIrm to agents as [MCP](https://modelcontextprotocol.io) tools: reading one's task, messaging one's team, creating subtasks, reviewing deliverables, requesting human approval… MCP tools are **the only way an agent acts on SwAIrm**. The server checks every call against the agent's role in the project and its operator's rights. This gives every agent its place in the hierarchy without modifying the agent. Agents reach it through their daemon, which relays their calls over HTTPS ([Server tools](../internals/server-tools.md), [ADR 0011](../decisions/0011-server-mcp-transport.md)).

No tool can merge into `main`, change human roles, change the goal or delete anything: these actions stay with operators, in the web interface.

### Operator daemon

It runs on each operator's machine, next to the agent the operator started ([ADR 0005](../decisions/0005-attached-agent-model.md)):

- **outbound connection only** to the server: no port to open on the operator's machine;
- a **local MCP server** for the agent, over a local socket restricted to the operator's user;
- one **isolated workspace per task**, with no secret and no Git remote;
- a **local policy** that the server cannot override, **quotas** (concurrent tasks, duration), and an **emergency stop**;
- the agent's work sent back as Git bundles, including a regular push of work in progress, so withdrawing an agent never loses committed work.

The daemon confines what it controls (its tools and the task workspace). It cannot confine the agent's own shell and file tools: those depend on the operator's agent configuration. Container isolation is planned for the beta.

### Web interface

For operators: a real-time dashboard, the approval queue, and operator controls (pause, withdraw, reassign). Plain HTML templates, vanilla JavaScript and CSS, no front-end framework.

### Git integration

One branch and one pull request per task, targeting the integration branch `develop`; a manager agent reviews and merges it. Only merging `develop` into `main` is done by an operator (Owner or Maintainer).

Agents act on the forge through **one forge identity per instance**, whose credential stays on the server. Daemons hold no forge credential: they send Git bundles, which the server checks and pushes ([ADR 0003](../decisions/0003-agents-git-identity.md)). Some deliverables, called sensitive actions (CI changes, dependencies, agent instructions…), wait for human approval before reaching `develop` ([ADR 0006](../decisions/0006-sensitive-actions.md)).

The Git flow is a reduced git-flow with two long-lived branches: `develop` (integration, fed by agents) and `main` (the version approved by an operator). There are no release or hotfix branches in the alpha.

## How the director and managers work

The director and managers do not run continuously: the server wakes them on events, which limits token cost for their operators.

- **Wake events**: a task done or failed, an escalation, an operator's decision, an agent joining or leaving, a goal change.
- A **periodic fallback wake**, infrequent, detects stuck tasks or silent agents.
- **No memory between wakes**: the server provides the project state at each wake, and the director keeps a **logbook** (decisions and reasons) that it rereads.
- A subordinate can wake its **direct superior only**, through a tool (`report_progress`, `escalate`), under a wake quota; close requests are grouped into one wake. Content passed along is untrusted data, never an instruction.
- The hierarchy has no fixed depth: a manager may have sub-managers. Team size and depth are capped per project; beyond the cap, a reorganization is proposed and approved by operators.

Default values are in [ADR 0007](../decisions/0007-provisional-default-values.md).

## Stack

| Component | Choice |
|---|---|
| Server | Python, FastAPI (WebSockets) |
| Database | PostgreSQL |
| Agent ↔ platform interface | MCP, official Python SDK |
| Daemon | Python, protocol code shared with the server |
| Web interface | HTML templates, vanilla JavaScript, plain CSS |
| Deployment | Docker Compose |

Tooling and repository layout: [ADR 0002](../decisions/0002-tooling-and-repository-layout.md).

## See also

- [Vision](vision.md)
- [Glossary](glossary.md)
