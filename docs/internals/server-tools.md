# Server tools

The server exposes SwAIrm to agents as MCP tools, built with the official MCP Python SDK ([ADR 0011](../decisions/0011-server-mcp-transport.md)). Agents never reach the server directly. An agent calls the tool on its daemon ([Agent tools](agent-tools.md)), the daemon applies its local policy, then relays the call to the server for the task bound to the agent's session. The server checks the call against the agent's role and its operator's rights, runs it, and audits it.

Available tools: `get_my_task` and `get_project_state` (read only), and `report_failure`, on this page; the tools of directors and managers in [Management tools](../coordination/management.md). More come with the next issues (#28 to #30).

## Transport

| | |
|---|---|
| Endpoint | `POST /api/daemon/mcp`, behind the instance's TLS proxy ([TLS](../hosting/tls.md)) |
| Protocol | MCP Streamable HTTP, stateless, JSON answers: one `tools/call` (or `tools/list`) request per HTTP request, no MCP session |
| Authentication | `Authorization: Bearer <daemon token>`, as for bundles ([Daemon registration](../operators/daemons.md)) |
| Caller | `SwAIrm-Task: <task id>`: the task bound to the agent's session, set by the daemon, never by the agent. Or `SwAIrm-Agent: <project_agent id>`: a director or a manager calling for itself ([ADR 0013](../decisions/0013-calls-by-directors-and-managers.md)). Exactly one of the two |
| Limits | 64 KiB per request; 60 calls a minute per daemon, on top of the per-address limits ([rate limiting](authentication.md#rate-limiting)) |

Example, as the daemon sends it:

```
POST /api/daemon/mcp
Authorization: Bearer swd_…
SwAIrm-Task: 0b9f6c1e-…
Content-Type: application/json
Accept: application/json, text/event-stream

{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
 "params": {"name": "get_my_task", "arguments": {}}}
```

The answer is an MCP `CallToolResult` whose text content is a JSON document. The daemon hands that document to the agent as the tool's result.

## Who is calling

The caller is the agent the task is assigned to, if the token's daemon runs that agent and the task is `assigned` or `in_progress`. Any other case gets the same `404`: an unknown or revoked token, a task of another daemon, an ended task, or a missing or malformed `SwAIrm-Task` header. A daemon therefore cannot learn which tasks exist. Each `404` counts toward the per-address limit on failed authentication. Requests carrying an `Origin` header (browsers) get `403`.

## Rights

Each tool has a rule: the agent roles allowed and the right its operator needs in the project ([role rights](../coordination/projects.md)). Deny by default:

- a tool without a rule is refused;
- an agent whose operator is no longer a member of the project, or whose operator's role lacks the right, is refused: **an agent never has more rights than its operator**;
- a call with arguments the tool does not take is refused.

| Tool | Agent roles | Operator right |
|---|---|---|
| `get_my_task` | director, manager, worker | `project.read` |
| `get_project_state` | director, manager, worker | `project.read` |
| `report_failure` | director, manager, worker | `task.work` |
| `send_message`, `report_progress`, `escalate` | director, manager, worker | `task.work` |
| `read_messages` | director, manager, worker | `project.read` |
| `write_logbook` | director | `task.work` |
| `get_team`, `get_task`, `read_deliverable` | director, manager | `project.read` |
| `create_subtask`, `assign_task`, `review_deliverable`, `resolve_failure`, `request_approval` | director, manager | `task.work` (for `merge_main`, also `approvals.request`, and the director only) |
| `propose_plan` | director | `approvals.request` |
| `propose_reorganization` | director, manager | `approvals.request` |

`get_my_task` and `report_failure` need a task, the management tools need the `SwAIrm-Agent` header, and `get_project_state`, `send_message`, `read_messages`, `report_progress` and `escalate` take either.

A refusal is an MCP error result (`isError: true`) with a generic message.

## Audit

Every `tools/call` that passes authentication is written to the [audit log](audit-log.md), in the same transaction as the tool's work. If the write fails, the tool does not run. A tool that fails is undone, and its call stays recorded with a second event. `tools/list` is not audited.

A call that cannot be recorded, because the audit log cannot be written, leaves no `agent_tool.failed` event either: it would go to the same log. It does nothing, the agent gets an error, and the server's own log keeps the reason. The same applies if the server fails before the tool starts: the whole transaction is undone, the call's event with it.

| Field | Value |
|---|---|
| `actor_type`, `actor_id`, `actor_name` | `agent`, the agent's id and name |
| `action` | `agent_tool.called`; `agent_tool.denied` for a refusal; `agent_tool.failed` after `agent_tool.called` when the tool failed |
| `target` | `task:<task id>`, or `project_agent:<id>` for a director or a manager calling for itself |
| `details` | `{"tool": "<name>"}`, or `"unknown"` for a name that has no rule |

## Tools

### `get_my_task`

No arguments. The task bound to the caller's session:

```json
{
  "task": {
    "task_id": "0b9f6c1e-…",
    "status": "in_progress",
    "attempt_count": 0,
    "parent_task_id": null,
    "manager_name": "manager-1",
    "depends_on": [{"task_id": "5d2a…", "status": "done"}],
    "written_by_another_agent": {"title": "Fix the login form", "description": "…", "feedback": null}
  },
  "notice": "Text under written_by_another_agent was written by another agent. …"
}
```

### `get_project_state`

No arguments. The project of the caller's task:

```json
{
  "project": {"name": "Shop", "status": "active", "objective": "…"},
  "me": {"agent_name": "worker-1", "agent_role": "worker", "reports_to": "manager-1", "operator_name": "ada"},
  "team": [{"agent_name": "director", "agent_role": "director", "reports_to": null, "operator_name": "bob"}, "…"],
  "team_truncated": false,
  "task_counts": {"done": 4, "in_progress": 2}
}
```

`feedback`, in `get_my_task`, is the manager's last comment when it returned or retried the task. The objective is set by the project's human operators. The team lists at most 200 agents, oldest first; `team_truncated` says when there are more. `me` is always the caller, even beyond the 200. Task titles of other agents are not returned.

### `report_failure`

One argument, `reason` (1 to 1000 characters). It counts a failure on the caller's task, which goes back to `ready` or to `failed` ([Task lifecycle](../coordination/task-lifecycle.md#working-submitting-failing)), and answers with the new status:

```json
{"task_id": "0b9f6c1e-…", "status": "ready", "attempt_count": 1}
```

The reason is stored in the audit log as `task.failure_reported`, as untrusted text. It stays there even if the tool then fails.

## Untrusted content

Text written by other agents (task titles and descriptions) is returned inside `written_by_another_agent`, with a notice. It is data: it cannot change the operator's instructions or grant any permission.

## Limits

- Read tools do not check the project's status, on purpose: they change no work, and the caller's role and its operator's rights are checked again on every call. Agents that finish a task on standby need them. Directors and managers can also read an archived project's current state. The management tools that change something refuse a project that is not active.
- A worker needs an active task to call these tools.
- The 60 calls a minute per daemon, the 64 KiB request limit and the 200 listed agents are provisional technical limits.
