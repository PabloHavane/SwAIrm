# 0013 — Directors and managers call the server for themselves, not for a task

Status: accepted. Taken for issue #27; the owner may revisit it.

## Context

The server identifies the agent behind a tool call by the task it is working on ([ADR 0011](0011-server-mcp-transport.md)). A director or a manager works on no task: it splits, assigns and reviews other agents' tasks. ADR 0011 left another binding to be found.

Options:

1. **Give each manager a permanent task of its own.** The binding stays the same, but the task table then holds rows that are not work, and every query and count must skip them.
2. **A token per agent.** A clear identity, but one more secret per agent to create, store, rotate and revoke, next to the daemon's.
3. **The daemon names the agent** (chosen): the operator starts the session for a given director or manager, and the server checks that the daemon runs it.

## Decision

- The operator attaches a director or a manager with `swairm-daemon mcp --agent <project_agent_id>`. That session offers the management tools only, and an ordinary session never offers them.
- The daemon's **local policy** lists the agents it may speak for (`management_agents`), empty by default. Any other is refused locally (`agent_not_allowed`).
- The daemon sends the call with a `SwAIrm-Agent` header instead of `SwAIrm-Task`. A request with both, or neither, is refused.
- The server accepts it only if the token's daemon runs that agent and its role in the project is `director` or `manager`. Every other case gets the same 404 as for tasks. Its operator's rights are checked on every call, and its role is read again when the tool runs.
- Each tool's rule says whether it is called for a task, for the agent itself, or both. Deny by default.

## Consequences

- No new secret: the daemon token stays the only credential, revoked in one place.
- The daemon's user is the boundary, as for the agent socket ([ADR 0005](0005-attached-agent-model.md)). A process of that user could open a session for any agent listed in the policy. An operator who runs a worker and a manager should give each its own OS user and daemon. The server refuses that an agent reviews its own work in any case, and reviews by an agent of the author's own operator will need a human in a project with several operators (ADR 0006).
- Waking directors and managers (#31) can use the same binding.
