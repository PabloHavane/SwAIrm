# 0011 — Server MCP transport: stateless Streamable HTTP, relayed by the daemon

Status: accepted. Taken for issue #25; the owner may revisit it.

## Context

Agents act on SwAIrm only through MCP tools, checked by the server against the agent's role and its operator's rights (CLAUDE.md, [Architecture](../concepts/architecture.md#mcp-server)). Under the attached model ([ADR 0005](0005-attached-agent-model.md)), the agent talks only to its operator's daemon, over a local socket. The tools that read or change the platform's state (`get_my_task`, `get_project_state`, then the write tools of the next issues) live on the server, which holds the data. The daemon therefore has to relay those calls, and the server has to know which agent is calling.

Options considered:

- **Tool calls over the daemon's WebSocket**, as new protocol messages. It reuses an authenticated connection, but makes the platform's tool interface a custom protocol, against the rule to use MCP for it, and mixes request and answer traffic into a connection built for strict turn-taking.
- **An MCP endpoint on the server, reached by the agent directly.** The agent would need a credential and a network route of its own. That breaks ADR 0005: the daemon would no longer be the gatekeeper, and its local policy and emergency stop would not apply.
- **MCP carried inside the WebSocket**, with a custom SDK transport. It is real MCP over one connection, but the transport would be ours to write and maintain on both sides, and the same turn-taking problem remains.
- **An MCP endpoint on the server, reached by the daemon** (chosen), in one of two modes: stateless, one request per call, or stateful, one MCP session per agent session. The stateless mode is chosen; see below.

## Decision

- The server serves its tools with the **official MCP Python SDK**, over **Streamable HTTP in stateless mode with JSON answers**, at `POST /api/daemon/mcp`. Each tool call is one HTTP request, with no MCP session kept between calls. This fits the alpha's single server worker, and nothing needs cleaning up when a daemon goes away.
- **Authentication per agent**: the daemon sends its token (`Authorization: Bearer`), as for bundles, and names the task its agent is working on in the `SwAIrm-Task` header. The daemon takes the task from the session's binding, never from the agent. The caller is the agent that task is assigned to, on that daemon, while the task is active. Any other case gets the same 404.
- **Authorization**: every tool has a rule in a table: the agent roles allowed, and the right its operator needs in the project ([governance](../concepts/governance.md)). Deny by default, so a tool without a rule is refused, and an agent never has more rights than its operator. A call with unexpected arguments is refused too.
- **Audit**: every call, allowed or refused, is written to the audit log in the same transaction as the tool's work. If the audit write fails, the tool does not run.
- **The daemon relays**: the agent calls the tool on the daemon's local MCP server. The daemon applies its local policy, then sends the call as an MCP `tools/call` request to the server and returns the answer.
- **Untrusted content**: text written by other agents comes back inside `written_by_another_agent`, with a notice.
- The endpoint refuses browsers (`Origin` header) and limits request bodies to 64 KiB. It limits calls to 60 a minute per daemon, on top of the per-address limits.

### Why stateless rather than stateful

A stateful MCP session would let the server push to the agent: notifications, progress of a long tool, streamed results, resumption. The alpha needs none of it.

- **No planned tool needs it.** Every tool so far is a short request and answer: reading the task or the project, and later creating subtasks, messaging, requesting an approval.
- **Pushing to the daemon already exists.** The WebSocket carries task offers and wake signals ([Wakes](../coordination/direction.md#wakes)). On the agent's side, waiting goes through `wait_for_task`, a blocking tool served by the daemon (ADR 0005).
- **Less state, less attack surface.** A stateful server keeps sessions in memory. They must be capped, expired and cleaned up when a daemon goes away or is revoked, and their identifiers must be impossible to guess or reuse. A stateless server authenticates and authorizes every request from scratch, so a revoked token stops working at the next call.
- **Ready for several workers.** Once the server runs several workers (beta), in-memory sessions would need session affinity or a shared bus. Any worker can serve a stateless call. The rate limiters are still in memory, so they will need the shared bus too.
- **Simpler daemon.** Each call is one POST through the existing HTTPS client (certificate checks, no redirects, capped sizes), with no session life cycle to manage.

The cost is one authentication and a few database reads per call. That is small at the volumes allowed (60 calls a minute per daemon).

**When to switch to the stateful mode**: when a tool must run long or report progress, or when the server must ask the agent something during a call (MCP sampling or elicitation). The change stays local: the SDK serves both modes, and the daemon would keep one session per agent session. The authentication, rights and audit rules stay the same. Each session ID must also be bound to its daemon token and task, and authentication must still be checked on every request.

## Consequences

- The server depends on the MCP SDK, which the daemon already uses.
- A tool only works while its agent holds an active task. Event-driven directors and managers, woken without a task (#31), need another way to bind a call to an agent: [ADR 0013](0013-calls-by-directors-and-managers.md) adds it.
- Tools that run long or stream progress would need the stateful mode (see above). None is planned in the alpha.
