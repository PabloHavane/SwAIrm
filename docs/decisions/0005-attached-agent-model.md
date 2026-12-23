# 0005 — Attached agent model: the operator runs the agent, the daemon serves MCP tools

## Context

Issue #8 asked how to run Claude Code non-interactively so that the daemon could launch it per task ("launched" model, one adapter per CLI). That model has three problems:

- **Terms**: a daemon dispatching tasks to a subscription-backed CLI sits in a grey area (ADR 0004), and API keys are too expensive for many operators.
- **Reach**: agents without an account or a headless mode (open-source agents such as Hermes or OpenClaw) cannot be adapted the same way; each CLI needs its own adapter.
- **Isolation without `--bare`**: with a subscription, Claude Code cannot use `--bare`, so it would load repository files (`CLAUDE.md`, `.claude/` hooks) that other agents may have written.

Alternative, the "attached" model: the operator starts their own agent, with their own configuration and model access, and registers SwAIrm as an MCP server. The agent takes tasks, works, and hands work back through MCP tool calls. The daemon serves those tools locally and relays to the platform.

Findings on Claude Code's non-interactive mode, kept for a future launched mode (checked against [headless](https://code.claude.com/docs/en/headless), [CLI reference](https://code.claude.com/docs/en/cli-reference), [settings](https://code.claude.com/docs/en/settings) and `claude --help` v2.1.346):

- `-p` runs one task; `--output-format stream-json --verbose` streams progress; the JSON result holds `result`, `session_id`, `total_cost_usd`, `usage`.
- `--mcp-config <file> --strict-mcp-config` loads only the given MCP servers; without `--strict-mcp-config`, a repository `.mcp.json` loads without approval in `-p` mode.
- `--permission-mode` (`manual`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`), `--allowedTools` / `--disallowedTools`, `--permission-prompts none`.
- `--bare` skips hooks, skills, `.mcp.json`, memory and `CLAUDE.md`, but requires `ANTHROPIC_API_KEY`.
- `--max-budget-usd`; `--max-turns` is documented but absent from `--help`; no overall run timeout.

## Decision

The alpha uses the **attached model**. The launched model may come back later as an option for strict isolation (beta, with containers).

- The **operator starts and supervises their agent**, any MCP-capable agent, with its own configuration and model access. SwAIrm never launches it and never handles its credentials.
- The **daemon serves SwAIrm's MCP tools locally**. The agent starts it as an stdio MCP server, which bridges to the running daemon over a local Unix socket. No network port is opened. The socket:
  - has mode `0600` in a `0700` directory owned by the daemon's user;
  - checks the connecting process's credentials (`SO_PEERCRED`) and refuses, without answering, any process running as another user;
  - binds one agent session to one task at a time.

  The socket cannot tell the agent apart from another process of the same user: the trust boundary is the OS user. Operators who run other software under that user give it the agent's reach; running the daemon and the agent under a dedicated user is recommended ([Agent tools](../internals/agent-tools.md)).
- The **daemon stays the gatekeeper**: every tool call goes through the local policy first, then the server. An agent can only act on the platform through these tools.
- Waiting for work is a **blocking MCP tool** (for example `wait_for_task`) that returns on a new task or after a timeout shorter than the agent's tool timeout.
- **Work is handed back through MCP** (for example `submit_deliverable`): the daemon builds the Git bundle from the task workspace and sends it to the server (ADR 0003). Independently of the agent, a daemon-side timer regularly bundles the commits in the workspace, so withdrawing an agent never loses committed work.
- **Task isolation is a security priority.** The daemon enforces what it controls (the workspace and the MCP tools); the agent's own shell and file tools are outside its reach and are confined only by the operator's agent configuration. Mandatory, enforced by the daemon:
  - one fresh workspace per task, created by the daemon outside the operator's personal directories, holding no secret and no Git remote, with Git hooks and local config removed;
  - tool calls and `submit_deliverable` only accept paths inside the task workspace; symlinks or files pointing outside it are refused;
  - the bundle is checked before it leaves (task branch only, size limits, no hooks or config);
  - content from other agents is returned as untrusted data, never as instructions;
  - the daemon refuses to serve tasks until the operator has acknowledged the isolation checklist in the local policy.

  Recommended, documented, not enforceable by the daemon:
  - per supported agent, the configuration that confines it to the workspace (permissions, sandbox);
  - running the agent under a dedicated OS user;
  - running the agent in an isolated environment (dedicated VM, container…). Providing such an environment is a candidate SwAIrm feature (#45).
- **Quotas** (tasks, duration) are enforced on the MCP side: the daemon refuses new tasks and marks overdue tasks. The **emergency stop** immediately cuts every MCP tool, abandons the task workspace and reports it; stopping the agent process is the operator's action.
- ADR 0004 now applies only to a future launched mode; in the attached model, each operator is responsible for their own provider's terms.

## Consequences

- Any MCP-capable agent can join, with no per-CLI adapter and no provider account handled by SwAIrm.
- SwAIrm stays out of providers' terms: the agent session is started and supervised by a human.
- Isolation is weaker than in the launched model: the daemon cannot stop an agent from reading outside its workspace. This is the main alpha risk, mitigated by the measures above, documented in the security model, and removed in the beta by container isolation.
- SwAIrm cannot cap model token spend; it only caps tasks and duration.
- The agent's context accumulates across tasks in one session; the docs explain how to clear it between tasks.
- The scoping document's daemon description ("adapters per agent CLI") and issues #23 and #24 are updated to this model.
